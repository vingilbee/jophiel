from sqlalchemy import CheckConstraint

from app.db.base import Base
from app.db.models import (
    CoreMemory,
    EpisodicMemory,
    LearningMemory,
)


def _constraint_names(table, kind):
    return {constraint.name for constraint in table.constraints if isinstance(constraint, kind)}


def test_cognitive_memory_tables_are_registered_without_legacy_long_term_table():
    assert {
        "core_memory",
        "episodic_memories",
        "page_lines",
        "learning_memories",
    } <= set(Base.metadata.tables)
    assert "long_term_memories" not in Base.metadata.tables
    # Facts became page lines (PLAN_MEMORY_SIMPLE.md, step 2).
    assert "semantic_memories" not in Base.metadata.tables
    # The cognitive per-conversation snapshot is retired: her open state lives in working memory (working_items).
    assert "working_memories" not in Base.metadata.tables


def test_core_memory_is_text_only_and_versioned():
    columns = set(CoreMemory.__table__.columns.keys())
    assert {"name", "schema_version", "version", "profile", "is_active"} <= columns
    assert {"identity", "traits", "perception_priors", "interpretation_biases", "drives",
            "action_style", "values", "learning_policy", "locked_fields"}.isdisjoint(columns)


def test_episodic_memory_keeps_evidence_and_provenance():
    assert {
        "conversation_id",
        "event_at",
        "source_message_ids",
        "emotional_significance",
        "consolidated_at",
    } <= set(EpisodicMemory.__table__.columns.keys())


def test_learning_memory_separates_prediction_from_feedback():
    columns = set(LearningMemory.__table__.columns.keys())
    assert {
        "situation",
        "perceived_cues",
        "predicted_interpretation",
        "selected_action",
        "outcome",
        "feedback",
        "feedback_source",
        "reward",
        "core_memory_version",
    } <= columns
    assert {
        "ck_learning_memory_feedback_source",
        "ck_learning_memory_reward",
        "ck_learning_memory_status",
    } <= _constraint_names(LearningMemory.__table__, CheckConstraint)
