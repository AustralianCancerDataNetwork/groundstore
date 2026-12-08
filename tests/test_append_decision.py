import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.schema import DropSchema

from groundstore import (
    DecisionStatus,
    MappingAppendConflict,
    MappingDecisionSpec,
    MappingInputSpec,
    MappingRunSpec,
    MappingStore,
    MappingSubmission,
)
from groundstore.engine import create_groundstore_engine
from groundstore.models import MappingDecision, MappingDecisionSubmission


@pytest.fixture(params=("sqlite", "postgresql"))
def append_store(request, tmp_path):
    if request.param == "sqlite":
        url = f"sqlite:///{tmp_path / 'review.db'}"
        with MappingStore.from_url(url) as store:
            yield store
        return

    url = os.environ.get("GROUNDSTORE_APPEND_TEST_POSTGRES")
    if not url:
        pytest.skip("Set GROUNDSTORE_APPEND_TEST_POSTGRES to an isolated test database")
    schema = f"append_test_{uuid4().hex}"
    with MappingStore.from_url(
        url, initialize=False, execution_options={"schema_translate_map": {None: schema}}
    ) as store:
        try:
            store.initialize_schema()
            yield store
        finally:
            with store.engine.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True, if_exists=True))


def _run(store, namespace="pbs", fingerprint="source"):
    run = store.get_or_create_run(
        MappingRunSpec(
            source_namespace=namespace,
            source_fingerprint=fingerprint,
            target_system="omop",
            target_release="omop-test",
            algorithm_version="test",
            policy_version="test",
        )
    )
    item = store.upsert_input(
        run.id,
        MappingInputSpec(
            source_namespace=namespace,
            source_kind="drug",
            source_key="123",
            source_fingerprint="123",
        ),
    )
    return run, item


def _write(store, item, submission, **options):
    return store.append_decision(
        item.id,
        MappingDecisionSpec(
            decision_status=DecisionStatus.UNMAPPABLE,
            metadata={"principal_kind": "unattested"},
        ),
        submission,
        **options,
    )


def _counts(store, item, scope):
    with store.engine.connect() as connection:
        return (
            connection.scalar(
                select(func.count())
                .select_from(MappingDecision)
                .where(MappingDecision.input_id == item.id)
            ),
            connection.scalar(
                select(func.count())
                .select_from(MappingDecisionSubmission)
                .where(MappingDecisionSubmission.scope == scope)
            ),
        )


def test_append_scope_validation_and_replay(append_store):
    store = append_store
    run, item = _run(store, fingerprint="scope")
    namespace_run, namespace_item = _run(store, "other", fingerprint="scope")
    submission = MappingSubmission("scope", "pbs", "omop", run.id, "first", 0)
    with pytest.raises(KeyError):
        _write(store, item, submission)
    store.set_run_review_open(
        run.id, source_namespace="pbs", target_system="omop", review_open=True
    )
    store.set_run_review_open(
        namespace_run.id, source_namespace="other", target_system="omop", review_open=True
    )
    with pytest.raises(KeyError):
        _write(store, namespace_item, replace(submission, run_id=namespace_run.id))

    def invalid(_spec):
        raise ValueError("invalid review")

    with pytest.raises(ValueError, match="invalid review"):
        _write(store, item, submission, validate=invalid)
    assert _counts(store, item, submission.scope) == (0, 0)

    first = _write(store, item, submission)
    second = _write(store, item, replace(submission, idempotency_key="second", expected_revision=1))
    assert first["revision"] == 1
    assert second["supersedes"] == first["record_id"]
    assert _write(store, item, replace(submission, run_id=None)) == {**first, "duplicate": True}
    with pytest.raises(MappingAppendConflict, match="different submission"):
        _write(store, item, replace(submission, expected_revision=2))
    assert _counts(store, item, submission.scope) == (2, 2)

    next_run, _next_item = _run(store, fingerprint="next-run")
    store.set_run_review_open(
        next_run.id, source_namespace="pbs", target_system="omop", review_open=True
    )
    assert store.latest_open_review_run("pbs", target_system="omop") == next_run.id
    with pytest.raises(KeyError):
        _write(store, item, replace(submission, run_id=None))
    assert _write(store, item, submission) == {**first, "duplicate": True}

    store.set_run_review_open(
        run.id, source_namespace="pbs", target_system="omop", review_open=False
    )
    assert not store.is_run_review_open(run.id)
    with pytest.raises(KeyError):
        _write(store, item, replace(submission, idempotency_key="third", expected_revision=2))


def test_append_concurrent_reviewers(append_store):
    store = append_store
    run, item = _run(store, fingerprint="concurrent")
    store.set_run_review_open(
        run.id, source_namespace="pbs", target_system="omop", review_open=True
    )
    barrier = Barrier(2)

    def review(key):
        barrier.wait(timeout=10)
        submission = MappingSubmission("concurrent", "pbs", "omop", run.id, key, 0)
        try:
            return _write(store, item, submission)["revision"]
        except MappingAppendConflict as exc:
            return exc.target

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = set(pool.map(review, ("reviewer-a", "reviewer-b")))

    assert results == {1, "expected_revision"}
    assert _counts(store, item, "concurrent") == (1, 1)


def test_readiness_never_creates_database_or_tables(tmp_path):
    path = tmp_path / "new.db"
    with MappingStore(create_groundstore_engine(f"sqlite:///{path}"), initialize=False) as store:
        assert not store.mapping_schema_ready()
        assert not store.append_schema_ready()
        assert not path.exists()
        store.initialize_schema()
        assert store.mapping_schema_ready()
        assert store.append_schema_ready()
