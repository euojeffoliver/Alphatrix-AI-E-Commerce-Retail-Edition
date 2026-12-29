"""remove_recruitment_age_disc_enneagram

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-22 15:00:00.000000

"""
from __future__ import annotations

import json
import re
from typing import Any, Sequence, Union

from alembic import context, op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0008'
down_revision: Union[str, Sequence[str], None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Chaves legadas de idade e perfis comportamentais removidas por privacidade (LGPD)
_REMOVED_ANSWER_KEYS = frozenset(
    {
        "age",
        "idade",
        "disc",
        "disc_profile",
        "enneagram",
        "enneagram_profile",
        "eneagrama",
    }
)
_AGE_SUMMARY_RE = re.compile(r"Idade\s*:\s*[^.]+\.?\s*", re.IGNORECASE)
_BEHAVIORAL_SUMMARY_RE = re.compile(
    r"Refer[eê]ncia\s+preliminar\s*:\s*DISC\s*=[^.]+\.?\s*",
    re.IGNORECASE,
)


def _scrub_legacy_candidate_records() -> None:
    """Limpa dados legados de idade, DISC e Eneagrama em JSON e resumo textual antes de dropar colunas."""
    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT id, interview_answers_json, evaluation_summary FROM candidates")
    ).fetchall()

    for row in rows:
        cand_id = row[0]
        raw_answers = row[1]
        raw_summary = row[2]

        parsed_answers: dict[str, Any]
        if isinstance(raw_answers, dict):
            parsed_answers = dict(raw_answers)
        elif isinstance(raw_answers, str) and raw_answers.strip():
            try:
                loaded = json.loads(raw_answers)
                parsed_answers = dict(loaded) if isinstance(loaded, dict) else {}
            except json.JSONDecodeError:
                parsed_answers = {}
        else:
            parsed_answers = {}

        cleaned_answers = {
            k: v
            for k, v in parsed_answers.items()
            if str(k).strip().lower() not in _REMOVED_ANSWER_KEYS
        }

        cleaned_summary = raw_summary
        if isinstance(raw_summary, str):
            cleaned_summary = _AGE_SUMMARY_RE.sub("", raw_summary)
            cleaned_summary = _BEHAVIORAL_SUMMARY_RE.sub("", cleaned_summary)
            cleaned_summary = re.sub(r"\s{2,}", " ", cleaned_summary).strip()

        if cleaned_answers != parsed_answers or cleaned_summary != raw_summary:
            conn.execute(
                sa.text(
                    "UPDATE candidates "
                    "SET interview_answers_json = :answers, evaluation_summary = :summary "
                    "WHERE id = :cid"
                ),
                {
                    "answers": json.dumps(cleaned_answers, ensure_ascii=False),
                    "summary": cleaned_summary,
                    "cid": cand_id,
                },
            )


def upgrade() -> None:
    """Remove coleta de idade e analise DISC/Eneagrama da tabela candidates."""
    if not context.is_offline_mode():
        _scrub_legacy_candidate_records()

    with op.batch_alter_table('candidates', schema=None) as batch_op:
        batch_op.drop_column('disc_profile')
        batch_op.drop_column('enneagram_profile')


def downgrade() -> None:
    """Restaura colunas anulaveis disc_profile e enneagram_profile (sem recriar dados apagados)."""
    with op.batch_alter_table('candidates', schema=None) as batch_op:
        batch_op.add_column(sa.Column('enneagram_profile', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('disc_profile', sa.String(length=64), nullable=True))
