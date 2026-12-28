from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "work"
sys.path.insert(0, str(WORK))

import fetch_official_data as pipeline  # noqa: E402
import prepare_cloudflare_private as private_deploy  # noqa: E402
from market_analysis import (  # noqa: E402
    PRIVATE_CLOUD_DISTRIBUTION_MODE,
    PUBLIC_DISTRIBUTION_MODE,
    build_analysis_payload,
    validate_analysis,
)
from prepare_cloudflare_private import (  # noqa: E402
    PrivateDeploymentError,
    prepare_private_site,
)
from validate_cloudflare_private import validate_private_site  # noqa: E402


def price_rows(count: int = 140) -> list[dict[str, float | str]]:
    start = date(2026, 1, 1)
    return [
        {
            "date": (start + timedelta(days=index)).isoformat(),
            "open": 40_000 + index,
            "high": 40_100 + index,
            "low": 39_900 + index,
            "close": 40_050 + index,
        }
        for index in range(count)
    ]


def analysis(mode: str) -> dict:
    rows = price_rows()
    latest_date = str(rows[-1]["date"])
    private = mode == PRIVATE_CLOUD_DISTRIBUTION_MODE
    return build_analysis_payload(
        rows,
        generated_at="2026-08-28T16:10:00+09:00",
        price_url="https://example.test/chart",
        per_rows=(
            [{"date": latest_date, "weightedPer": 18.0, "indexPer": 23.0,
              "weightedPbr": 1.6, "indexPbr": 2.0, "close": 40_189.0,
              "eps": round(40_189 / 23, 2), "bps": round(40_189 / 2, 2)}]
            if private
            else []
        ),
        per_source=(
            {"status": "available", "url": "https://example.test/per", "asOf": latest_date}
            if private
            else {"status": "permission-required", "url": "https://example.test/per"}
        ),
        margin={"status": "available" if private else "permission-required", "rows": []},
        investor={"status": "available" if private else "permission-required", "rows": []},
        breadth={"status": "available", "rows": []},
        distribution_mode=mode,
    )


class CloudflarePrivateTests(unittest.TestCase):
    def test_public_analysis_rejects_daily_margin_rows(self) -> None:
        payload = analysis(PUBLIC_DISTRIBUTION_MODE)
        payload["nikkeiMarginDaily"] = {"status": "available", "rows": [{"date": "2026-10-07"}]}
        self.assertTrue(any("日次信用残" in item for item in validate_analysis(payload, public_only=True)))

    def test_public_analysis_rejects_per_and_weekly_restricted_rows(self) -> None:
        for key in ("per", "margin", "investorFlows"):
            with self.subTest(key=key):
                payload = analysis(PUBLIC_DISTRIBUTION_MODE)
                payload[key] = {"status": "available", "rows": [{"date": "2026-10-08"}]}
                self.assertTrue(any(key in item for item in validate_analysis(payload, public_only=True)))

    def test_service_header_is_attached_only_when_configured(self) -> None:
        with patch.dict(
            pipeline.os.environ,
            {"PRIVATE_SERVICE_TOKEN": "service-secret"},
        ):
            headers = pipeline._remote_auth_headers()
        self.assertEqual(headers["X-Capital-Radar-Service"], "service-secret")

        with patch.dict(
            pipeline.os.environ,
            {"PRIVATE_SERVICE_TOKEN": ""},
        ):
            self.assertEqual(pipeline._remote_auth_headers(), {})

    def test_private_stage_overrides_analysis_and_keeps_public_source_safe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public_site = root / "outputs"
            (public_site / "data").mkdir(parents=True)
            (public_site / "investment-candidate-app.html").write_text(
                "<!doctype html><title>Capital Gain Radar</title>",
                encoding="utf-8",
            )
            (public_site / "data" / "nikkei225-analysis.json").write_text(
                json.dumps(analysis(PUBLIC_DISTRIBUTION_MODE)),
                encoding="utf-8",
            )
            private_analysis = root / "private-analysis.json"
            private_analysis.write_text(
                json.dumps(analysis(PRIVATE_CLOUD_DISTRIBUTION_MODE)),
                encoding="utf-8",
            )
            destination = root / "private-site"
            financial_state = root / "fundamentals-state-v1.json"
            financial_state.write_text(json.dumps({
                "schemaVersion": 1, "generatedAt": "2026-08-28T16:10:00+09:00",
                "companies": {}, "reportIndex": {},
            }), encoding="utf-8")
            (public_site / "data" / "latest-candidates.json").write_text(
                json.dumps({"generatedAt": "2026-08-28T16:10:00+09:00"}), encoding="utf-8",
            )

            prepare_private_site(
                public_site=public_site,
                private_analysis=private_analysis,
                destination=destination,
                generated_at="2026-08-28T16:10:00+09:00",
                financial_state_path=financial_state,
            )

            deployed = json.loads(
                (destination / "data" / "nikkei225-analysis.json").read_text(encoding="utf-8")
            )
            still_public = json.loads(
                (public_site / "data" / "nikkei225-analysis.json").read_text(encoding="utf-8")
            )
            self.assertEqual(deployed["distributionMode"], PRIVATE_CLOUD_DISTRIBUTION_MODE)
            self.assertEqual(still_public["distributionMode"], PUBLIC_DISTRIBUTION_MODE)
            self.assertFalse((public_site / "data" / "fundamentals-state-v1.json").exists())
            self.assertTrue((destination / "data" / "fundamentals-state-v1.json").exists())
            self.assertEqual(validate_private_site(destination, public_site=public_site), [])
            candidates_path = destination / "data" / "latest-candidates.json"
            candidates = json.loads(candidates_path.read_text(encoding="utf-8"))
            candidates["valuationHistorySummary"] = {"schemaVersion": 1}
            candidates_path.write_text(json.dumps(candidates), encoding="utf-8")
            self.assertTrue(any("バリュエーション履歴" in error
                                for error in validate_private_site(destination, public_site=public_site)))

    def test_private_stage_rejects_public_analysis_as_private_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public_site = root / "outputs"
            (public_site / "data").mkdir(parents=True)
            (public_site / "investment-candidate-app.html").write_text("app", encoding="utf-8")
            payload = analysis(PUBLIC_DISTRIBUTION_MODE)
            public_path = public_site / "data" / "nikkei225-analysis.json"
            public_path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(PrivateDeploymentError, "private-cloud"):
                prepare_private_site(
                    public_site=public_site,
                    private_analysis=public_path,
                    destination=root / "private-site",
                )

    def test_private_validation_rejects_cloudflare_oversized_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public_site = root / "outputs"
            (public_site / "data").mkdir(parents=True)
            (public_site / "investment-candidate-app.html").write_text("app", encoding="utf-8")
            (public_site / "data" / "nikkei225-analysis.json").write_text(
                json.dumps(analysis(PUBLIC_DISTRIBUTION_MODE)),
                encoding="utf-8",
            )
            private_analysis = root / "private-analysis.json"
            private_analysis.write_text(
                json.dumps(analysis(PRIVATE_CLOUD_DISTRIBUTION_MODE)),
                encoding="utf-8",
            )
            destination = root / "private-site"
            prepare_private_site(
                public_site=public_site,
                private_analysis=private_analysis,
                destination=destination,
            )
            oversized = destination / "data" / "oversized.json"
            with oversized.open("wb") as stream:
                stream.truncate(25 * 1024 * 1024)

            errors = validate_private_site(destination, public_site=public_site)

        self.assertTrue(any("25MiB" in error and "oversized.json" in error for error in errors))

    def test_private_stage_shards_large_ranking_without_changing_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public_site = root / "outputs"
            (public_site / "data").mkdir(parents=True)
            (public_site / "investment-candidate-app.html").write_text("app", encoding="utf-8")
            (public_site / "data" / "nikkei225-analysis.json").write_text(
                json.dumps(analysis(PUBLIC_DISTRIBUTION_MODE)), encoding="utf-8",
            )
            private_analysis = root / "private-analysis.json"
            private_analysis.write_text(
                json.dumps(analysis(PRIVATE_CLOUD_DISTRIBUTION_MODE)), encoding="utf-8",
            )
            candidate_path = public_site / "data" / "latest-candidates.json"
            original = {
                "generatedAt": "2026-10-22T18:30:00+09:00",
                "scoreVersion": "3.0.0", "factorVersion": "test-v1",
                "searchUniverse": [
                    {"code": f"{index:04d}", "score": 70 + index, "note": "x" * 500}
                    for index in range(3)
                ],
            }
            candidate_path.write_text(json.dumps(original), encoding="utf-8")
            source_bytes = candidate_path.read_bytes()
            with (patch.object(private_deploy, "MAX_INLINE_CANDIDATES_BYTES", 300),
                  patch.object(private_deploy, "MAX_CANDIDATE_SHARD_BYTES", 2200)):
                destination = prepare_private_site(
                    public_site=public_site, private_analysis=private_analysis,
                    destination=root / "private-site",
                )
            self.assertEqual(candidate_path.read_bytes(), source_bytes)
            manifest = json.loads((destination / "data" / "latest-candidates.json").read_text(encoding="utf-8"))
            bundle = manifest["searchUniverseBundle"]
            self.assertEqual(manifest["searchUniverse"], [])
            self.assertEqual(bundle["recordCount"], 3)
            self.assertGreater(len(bundle["shards"]), 1)
            self.assertEqual(validate_private_site(destination, public_site=public_site), [])
            (destination / bundle["shards"][0]["url"]).unlink()
            self.assertTrue(any("ランキングJSON" in error for error in validate_private_site(destination, public_site=public_site)))

    def test_private_stage_shards_large_weekly_predictions_without_changing_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public_site = root / "outputs"
            (public_site / "data").mkdir(parents=True)
            (public_site / "investment-candidate-app.html").write_text("app", encoding="utf-8")
            (public_site / "data" / "nikkei225-analysis.json").write_text(
                json.dumps(analysis(PUBLIC_DISTRIBUTION_MODE)), encoding="utf-8",
            )
            private_analysis = root / "private-analysis.json"
            private_analysis.write_text(
                json.dumps(analysis(PRIVATE_CLOUD_DISTRIBUTION_MODE)), encoding="utf-8",
            )
            (public_site / "data" / "latest-candidates.json").write_text(
                json.dumps({
                    "generatedAt": "2026-12-25T17:48:29+09:00",
                    "scoreVersion": "3.0.0",
                    "factorVersion": "test-v1",
                    "weeklyPredictionSummary": {"status": "collecting", "recordCount": 3},
                }),
                encoding="utf-8",
            )
            predictions_path = public_site / "data" / "weekly-predictions-v1.json"
            original = {
                "schemaVersion": 1,
                "predictionVersion": "weekly-prediction-v1.0",
                "labelVersion": "next-open-5sessions-target-stop-v1.0",
                "weeklyTargetVersion": "weekly-5pct-v1.0",
                "scoreVersion": "3.0.0",
                "factorVersion": "test-v1",
                "priceBasis": "adjusted-ohlc",
                "generatedAt": "2026-12-25T17:48:29+09:00",
                "recordCount": 3,
                "records": [
                    {"predictionId": f"pred-{index:03d}", "note": "x" * 500}
                    for index in range(3)
                ],
            }
            predictions_path.write_text(json.dumps(original), encoding="utf-8")
            source_bytes = predictions_path.read_bytes()
            with (patch.object(private_deploy, "MAX_INLINE_PREDICTIONS_BYTES", 300),
                  patch.object(private_deploy, "MAX_PREDICTION_SHARD_BYTES", 2200)):
                destination = prepare_private_site(
                    public_site=public_site,
                    private_analysis=private_analysis,
                    destination=root / "private-site",
                )
            self.assertEqual(predictions_path.read_bytes(), source_bytes)
            manifest = json.loads((destination / "data" / "weekly-predictions-v1.json").read_text(encoding="utf-8"))
            bundle = manifest["recordsBundle"]
            self.assertEqual(manifest["records"], [])
            self.assertEqual(manifest["recordCount"], 3)
            self.assertEqual(bundle["recordCount"], 3)
            self.assertGreater(len(bundle["shards"]), 1)
            self.assertEqual(validate_private_site(destination, public_site=public_site), [])
            (destination / bundle["shards"][0]["url"]).unlink()
            self.assertTrue(
                any("週5%予測分割" in error for error in validate_private_site(destination, public_site=public_site))
            )

    def test_private_validation_requires_weekly_predictions_when_declared(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public_site = root / "outputs"
            (public_site / "data").mkdir(parents=True)
            (public_site / "investment-candidate-app.html").write_text("app", encoding="utf-8")
            (public_site / "data" / "nikkei225-analysis.json").write_text(
                json.dumps(analysis(PUBLIC_DISTRIBUTION_MODE)), encoding="utf-8",
            )
            private_analysis = root / "private-analysis.json"
            private_analysis.write_text(
                json.dumps(analysis(PRIVATE_CLOUD_DISTRIBUTION_MODE)), encoding="utf-8",
            )
            (public_site / "data" / "latest-candidates.json").write_text(
                json.dumps({
                    "generatedAt": "2026-12-25T17:48:29+09:00",
                    "weeklyPredictionSummary": {"status": "collecting", "recordCount": 0},
                }),
                encoding="utf-8",
            )
            destination = prepare_private_site(
                public_site=public_site,
                private_analysis=private_analysis,
                destination=root / "private-site",
            )
            errors = validate_private_site(destination, public_site=public_site)
            self.assertTrue(any("週5%予測台帳" in error for error in errors))

    def test_password_middleware_uses_signed_secure_cookie_and_fails_closed(self) -> None:
        source = (
            ROOT / "cloudflare" / "functions" / "_middleware.js"
        ).read_text(encoding="utf-8")
        for expected in (
            "PRIVATE_APP_PASSWORD",
            "PRIVATE_SESSION_SECRET",
            "PRIVATE_SERVICE_TOKEN",
            "crypto.subtle.sign",
            "constantTimeEqual",
            "HttpOnly; Secure; SameSite=Strict",
            'return response("Private application authentication is not configured.", 503)',
            'url.pathname === "/_auth/logout"',
        ):
            self.assertIn(expected, source)
        self.assertNotIn("PRIVATE_APP_PASSWORD =", source)

        html = (ROOT / "outputs" / "investment-candidate-app.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('action="/_auth/logout"', html)
        self.assertIn("el.privateLogoutForm.hidden = !privateCloud", html)

    def test_workflow_is_disabled_until_explicit_setup_and_uses_password_secret(self) -> None:
        workflow = (
            ROOT / ".github" / "workflows" / "deploy-cloudflare-private.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("CLOUDFLARE_PRIVATE_DEPLOYMENT_ENABLED", workflow)
        self.assertIn("NIKKEI_PRIVATE_CLOUD_USE_CONFIRMED", workflow)
        self.assertIn("PRIVATE_SERVICE_TOKEN", workflow)
        self.assertIn("python work/validate_cloudflare_private.py", workflow)
        self.assertIn("workingDirectory: .private-deploy", workflow)
        self.assertIn("pages deploy .", workflow)


if __name__ == "__main__":
    unittest.main()
