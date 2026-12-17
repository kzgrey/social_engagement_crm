from __future__ import annotations

import unittest

from kass_contracts import AssignmentSource
from kass_enricher.models import (
    PERSON_NAME_NORMALIZATION_PIPELINE,
    PersonNameCandidate,
)
from kass_enricher.pipelines.person_name_normalizer import (
    PERSON_NAME_NORMALIZER_VERSION,
    PersonNameNormalizer,
    normalize_person_name_deterministic,
)
from kass_enricher.postgres_repository import PostgresEnrichmentRepository
from kass_enricher.service import EnricherService


class _FakeConfig:
    enabled = True
    model = "gpt-4o-mini"


class _FakeOpenAIAnalyzer:
    config = _FakeConfig()

    def __init__(self, mapping: dict[str, dict]) -> None:
        self.mapping = mapping
        self.batches: list[list[dict]] = []

    def normalize_person_names(self, candidates: list[dict]) -> list[dict]:
        self.batches.append(candidates)
        return [
            self.mapping[c["person_id"]]
            for c in candidates
            if c["person_id"] in self.mapping
        ]


class _FakeEnrichCursor:
    def __init__(self, state: "_FakeEnrichDb") -> None:
        self.state = state
        self._rows: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> bool:
        return False

    def execute(self, sql: str, params=None) -> None:
        norm = " ".join(sql.split())
        self.state.executed.append((norm, params))
        self._rows = self.state.handle_query(norm, params)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeEnrichConn:
    def __init__(self, state: "_FakeEnrichDb") -> None:
        self.state = state

    def cursor(self):
        return _FakeEnrichCursor(self.state)

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


class _FakeEnrichDb:
    def __init__(self) -> None:
        self.executed: list[tuple[str, object]] = []
        self.people: dict[str, dict] = {
            "p-eva": {
                "person_id": "p-eva",
                "project_id": "ZackKass_LinkedIn",
                "current_name": "🧚🏻‍♂️ Eva Bandelj ⚡️",
                "raw_name": "🧚🏻‍♂️ Eva Bandelj ⚡️",
                "vanity_name": "eva-bandelj",
                "profile_url": "https://www.linkedin.com/in/eva-bandelj",
                "username": None,
            },
            "p-human": {
                "person_id": "p-human",
                "project_id": "ZackKass_LinkedIn",
                "current_name": "Dr. Human Override",
                "raw_name": "Dr. Human Override 🚀",
                "vanity_name": "human-override",
                "profile_url": "https://www.linkedin.com/in/human-override",
                "username": None,
            },
        }
        self.normalizations: dict[str, dict] = {
            "p-human": {"assignment_source": "human", "raw_name": "Dr. Human Override 🚀"}
        }
        self.entity_states: dict[tuple[str, str, str], dict] = {}
        self.changes: list[dict] = []

    def connect(self, _dsn: str) -> _FakeEnrichConn:
        return _FakeEnrichConn(self)

    def handle_query(self, sql: str, params):
        if "FROM canonical.people p" in sql and "person_name_normalizations pnn" in sql:
            rows = []
            for pid, p in self.people.items():
                norm = self.normalizations.get(pid)
                if norm and norm.get("assignment_source") == "human":
                    continue
                rows.append(dict(p))
            return rows

        if sql.startswith("SELECT assignment_source FROM enrichment.person_name_normalizations"):
            norm = self.normalizations.get(params[0])
            return [norm] if norm else []

        if sql.startswith("SELECT name FROM canonical.people WHERE id = %s"):
            p = self.people.get(params[0])
            return [{"name": p["current_name"]}] if p else []

        if sql.startswith("UPDATE canonical.people SET name = %s WHERE id = %s"):
            new_name, pid = params
            self.people[pid]["current_name"] = new_name
            return []

        if sql.startswith("INSERT INTO enrichment.person_name_normalizations"):
            pid = params[0]
            existing = self.normalizations.get(pid)
            if not existing or existing.get("assignment_source") != "human":
                self.normalizations[pid] = {
                    "person_id": pid,
                    "raw_name": params[2],
                    "normalized_name": params[3],
                    "first_name": params[4],
                    "last_name": params[5],
                    "stripped_extras": params[6],
                    "assignment_source": params[7],
                    "model_or_rule_version": params[9],
                }
            return []

        if "enrichment.entity_state" in sql and sql.startswith("INSERT INTO"):
            key = (params[0], params[1], params[2])
            self.entity_states[key] = {"status": params[7], "model": params[6]}
            return []

        if "COALESCE(MAX(revision), 0)" in sql:
            return [{"max_rev": 0}]

        if sql.startswith("INSERT INTO enrichment.enrichment_changes"):
            self.changes.append({"entity_id": params[3], "evidence": params[10]})
            return []

        if "FROM canonical.platform_identities pi" in sql and "es.pipeline_name" in sql:
            return []

        return []


class PersonNameNormalizationTests(unittest.TestCase):
    def test_deterministic_cleaning_preserves_diacritics_and_flags_catchphrases(self) -> None:
        eva = normalize_person_name_deterministic(
            "🧚🏻‍♂️ Eva Bandelj ⚡️",
            vanity_name="eva-bandelj",
        )
        self.assertEqual(eva.cleaned_name, "Eva Bandelj")
        self.assertEqual((eva.first_name, eva.last_name), ("Eva", "Bandelj"))
        self.assertFalse(eva.needs_llm)

        jack = normalize_person_name_deterministic(
            "Jack Hansen, CFP®, ChFC®",
            vanity_name="jack-hansen-01",
        )
        self.assertEqual(jack.cleaned_name, "Jack Hansen")
        self.assertFalse(jack.needs_llm)

        tagline = normalize_person_name_deterministic(
            "Jane Doe | AI Keynote Speaker • Ex-Google",
            vanity_name="jane-doe",
        )
        self.assertEqual(tagline.cleaned_name, "Jane Doe")
        self.assertFalse(tagline.needs_llm)

        accented = normalize_person_name_deterministic(
            "Claudia Núñez Sañudo (She/Her)",
            vanity_name="claudia-nunez",
        )
        self.assertEqual(accented.cleaned_name, "Claudia Núñez Sañudo")

        stylized = normalize_person_name_deterministic("𝐌𝐚𝐫𝐤 𝐋𝐞𝐞", vanity_name="mark-lee")
        self.assertEqual(stylized.cleaned_name, "Mark Lee")
        self.assertFalse(stylized.needs_llm)

        dan = normalize_person_name_deterministic(
            'Dan "Brander" Utt',
            vanity_name="dan-utt",
        )
        self.assertTrue(dan.needs_llm)

        handle = normalize_person_name_deterministic("zackkass", vanity_name="zackkass")
        self.assertTrue(handle.needs_llm)

        # Multi-credential and acronym cases observed in live LinkedIn data
        self.assertEqual(
            normalize_person_name_deterministic("Rob Oosterhuis CCM, CCE, PGA, CAM").cleaned_name,
            "Rob Oosterhuis",
        )
        self.assertEqual(
            normalize_person_name_deterministic("Spenser Villwock, MBA, MNM, IOM, CAE, AAiP").cleaned_name,
            "Spenser Villwock",
        )
        self.assertEqual(
            normalize_person_name_deterministic("Amy Reeder Worley, JD, CIPP, CIPM, CISSP, AIGP").cleaned_name,
            "Amy Reeder Worley",
        )
        self.assertEqual(
            normalize_person_name_deterministic("Theresa Wilson SHRM-SCP SPHR").cleaned_name,
            "Theresa Wilson",
        )
        self.assertEqual(
            normalize_person_name_deterministic("Dale Falk Jr").cleaned_name,
            "Dale Falk Jr",
        )
        jim = normalize_person_name_deterministic("Jim Connell, CPA, Financial Advisor")
        self.assertTrue(jim.needs_llm)

        hari = normalize_person_name_deterministic("@Hari Nair")
        self.assertEqual(hari.cleaned_name, "Hari Nair")
        self.assertFalse(hari.needs_llm)
        self.assertEqual(
            normalize_person_name_deterministic("@Nicole Ramirez").cleaned_name,
            "Nicole Ramirez",
        )

    def test_two_tier_batch_uses_openai_only_for_ambiguous_names(self) -> None:
        candidates = [
            PersonNameCandidate("p-clean", "ZackKass_LinkedIn", "🧚🏻‍♂️ Eva Bandelj", "🧚🏻‍♂️ Eva Bandelj", "eva-bandelj"),
            PersonNameCandidate("p-quote", "ZackKass_LinkedIn", 'Dan "Brander" Utt 🚀', 'Dan "Brander" Utt 🚀', "dan-utt"),
            PersonNameCandidate("p-handle", "ZackKass_LinkedIn", "zackkass", "zackkass", "zackkass"),
        ]
        analyzer = _FakeOpenAIAnalyzer(
            {
                "p-quote": {
                    "person_id": "p-quote",
                    "normalized_name": "Dan Utt",
                    "first_name": "Dan",
                    "last_name": "Utt",
                    "stripped_extras": 'nickname "Brander"',
                    "confidence": 0.97,
                },
                "p-handle": {
                    "person_id": "p-handle",
                    "normalized_name": "Zack Kass",
                    "first_name": "Zack",
                    "last_name": "Kass",
                    "stripped_extras": None,
                    "confidence": 0.99,
                },
            }
        )
        normalizer = PersonNameNormalizer(batch_size=10)
        results = normalizer.normalize_batch(candidates, openai_analyzer=analyzer)

        # Only ambiguous rows sent to OpenAI (p-clean handled deterministically)
        self.assertEqual(len(analyzer.batches), 1)
        sent_ids = [item["person_id"] for item in analyzer.batches[0]]
        self.assertEqual(sent_ids, ["p-quote", "p-handle"])

        by_id = {r.person_id: r for r in results}
        self.assertEqual(by_id["p-clean"].normalized_name, "Eva Bandelj")
        self.assertEqual(by_id["p-clean"].assignment_source, AssignmentSource.RULE)
        self.assertEqual(by_id["p-quote"].normalized_name, "Dan Utt")
        self.assertEqual(by_id["p-quote"].assignment_source, AssignmentSource.AI)
        self.assertEqual(by_id["p-handle"].normalized_name, "Zack Kass")

    def test_repository_and_service_stage_identities_protects_human_overrides(self) -> None:
        db = _FakeEnrichDb()
        repo = PostgresEnrichmentRepository(
            "postgresql://u:p@h:5432/db",
            connect_fn=db.connect,
        )
        service = EnricherService(repository=repo)
        summary = service.run_backfill_scan(
            project_id="ZackKass_LinkedIn",
            stage="identities",
            people_limit=0,
        )
        self.assertEqual(summary.people_found, 1)
        self.assertEqual(summary.people_normalized, 1)
        self.assertEqual(db.people["p-eva"]["current_name"], "Eva Bandelj")
        self.assertEqual(db.people["p-human"]["current_name"], "Dr. Human Override")
        self.assertEqual(
            db.entity_states[("Person", "p-eva", PERSON_NAME_NORMALIZATION_PIPELINE)]["status"],
            "succeeded",
        )
        self.assertEqual(len(db.changes), 1)


if __name__ == "__main__":
    unittest.main()
