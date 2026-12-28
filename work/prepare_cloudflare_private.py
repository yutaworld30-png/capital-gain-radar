from __future__ import annotations

import argparse
import json
import math
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from fundamental_store import STATE_PATH, validate_state

from market_analysis import (
    PRIVATE_CLOUD_DISTRIBUTION_MODE,
    PRIVATE_OUTPUT,
    PUBLIC_DISTRIBUTION_MODE,
    VALUATION_BASIS,
    VALUATION_CALCULATION_VERSION,
    validate_analysis,
)
from weekly_prediction import PREDICTION_BUNDLE_META_KEYS


ROOT = Path(__file__).resolve().parents[1]
PUBLIC_SITE = ROOT / "outputs"
PRIVATE_SITE = ROOT / ".private-deploy"
AUTH_SOURCE = ROOT / "cloudflare" / "functions"
PRIVATE_MARKER = "private-deployment.json"
MAX_INLINE_CANDIDATES_BYTES = 16 * 1024 * 1024
MAX_CANDIDATE_SHARD_BYTES = 8 * 1024 * 1024
MAX_INLINE_PREDICTIONS_BYTES = 16 * 1024 * 1024
MAX_PREDICTION_SHARD_BYTES = 8 * 1024 * 1024


class PrivateDeploymentError(RuntimeError):
    pass


def _load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise PrivateDeploymentError(f"{label}を読み込めません: {error}") from error
    if not isinstance(payload, dict):
        raise PrivateDeploymentError(f"{label}がJSONオブジェクトではありません。")
    return payload


def validate_private_analysis(payload: object) -> list[str]:
    errors = validate_analysis(payload)
    if not isinstance(payload, dict):
        return errors
    if payload.get("distributionMode") != PRIVATE_CLOUD_DISTRIBUTION_MODE:
        errors.append("日経225分析がprivate-cloudモードではありません。")
    per = payload.get("per") if isinstance(payload.get("per"), dict) else {}
    reference = per.get("reference") if isinstance(per.get("reference"), dict) else {}
    if (
        per.get("status") != "available"
        or per.get("valuationBasis") != VALUATION_BASIS
        or per.get("calculationVersion") != VALUATION_CALCULATION_VERSION
        or reference.get("valuationBasis") != VALUATION_BASIS
        or any(
            not isinstance(reference.get(key), (int, float))
            or isinstance(reference.get(key), bool)
            or not math.isfinite(reference[key]) or reference[key] <= 0
            for key in ("weightedPer", "weightedPbr", "eps", "bps", "lowerPrice", "upperPrice")
        )
    ):
        errors.append("本人限定版に表示する日経平均PER・PBR・EPS・BPSが利用可能ではありません。")
    return list(dict.fromkeys(errors))


def shard_private_candidates(path: Path) -> None:
    if not path.is_file() or path.stat().st_size <= MAX_INLINE_CANDIDATES_BYTES:
        return
    payload = _load_json(path, "銘柄JSON")
    rows = payload.get("searchUniverse")
    if not isinstance(rows, list) or not rows:
        raise PrivateDeploymentError("分割するランキング母集団がありません。")
    shard_dir = path.parent / "search-universe"
    shard_dir.mkdir(exist_ok=True)
    shards: list[dict[str, object]] = []
    part: list[object] = []
    part_bytes = 512

    def flush() -> None:
        nonlocal part_bytes
        if not part:
            return
        index = len(shards)
        name = f"part-{index:03d}.json"
        shard = {
            "schemaVersion": 1,
            "generatedAt": payload.get("generatedAt"),
            "scoreVersion": payload.get("scoreVersion"),
            "factorVersion": payload.get("factorVersion"),
            "rows": part[:],
        }
        encoded = json.dumps(shard, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_CANDIDATE_SHARD_BYTES:
            raise PrivateDeploymentError(f"ランキング分割ファイルが大きすぎます: {name}")
        (shard_dir / name).write_bytes(encoded)
        shards.append({"url": f"data/search-universe/{name}", "rowCount": len(part)})
        part.clear()
        part_bytes = 512

    for row in rows:
        row_bytes = len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if part and part_bytes + row_bytes + 1 > MAX_CANDIDATE_SHARD_BYTES // 2:
            flush()
        part.append(row)
        part_bytes += row_bytes + 1
    flush()
    payload["searchUniverse"] = []
    payload["searchUniverseBundle"] = {
        "schemaVersion": 1,
        "status": "available",
        "generatedAt": payload.get("generatedAt"),
        "scoreVersion": payload.get("scoreVersion"),
        "factorVersion": payload.get("factorVersion"),
        "recordCount": len(rows),
        "shards": shards,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def shard_private_weekly_predictions(path: Path) -> None:
    if not path.is_file() or path.stat().st_size <= MAX_INLINE_PREDICTIONS_BYTES:
        return
    payload = _load_json(path, "週5%予測台帳JSON")
    if isinstance(payload.get("recordsBundle"), dict) and payload.get("records") == []:
        return
    records = payload.get("records")
    if not isinstance(records, list) or not records:
        raise PrivateDeploymentError("分割する週5%予測レコードがありません。")
    shard_dir = path.parent / "weekly-predictions"
    if shard_dir.exists():
        shutil.rmtree(shard_dir)
    shard_dir.mkdir(exist_ok=True)
    metadata = {key: payload.get(key) for key in PREDICTION_BUNDLE_META_KEYS}
    shards: list[dict[str, object]] = []
    part: list[object] = []
    part_bytes = 512

    def flush() -> None:
        nonlocal part_bytes
        if not part:
            return
        index = len(shards)
        if index >= 1000:
            raise PrivateDeploymentError("週5%予測分割ファイル数が上限を超えました。")
        name = f"part-{index:03d}.json"
        shard = {
            "schemaVersion": 1,
            "generatedAt": payload.get("generatedAt"),
            **metadata,
            "records": part[:],
        }
        encoded = json.dumps(shard, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_PREDICTION_SHARD_BYTES:
            raise PrivateDeploymentError(f"週5%予測分割ファイルが大きすぎます: {name}")
        (shard_dir / name).write_bytes(encoded)
        shards.append({"url": f"data/weekly-predictions/{name}", "recordCount": len(part)})
        part.clear()
        part_bytes = 512

    for record in records:
        row_bytes = len(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if part and part_bytes + row_bytes + 1 > MAX_PREDICTION_SHARD_BYTES // 2:
            flush()
        part.append(record)
        part_bytes += row_bytes + 1
    flush()
    payload["recordCount"] = len(records)
    payload["records"] = []
    payload["recordsBundle"] = {
        "schemaVersion": 1,
        "status": "available",
        "generatedAt": payload.get("generatedAt"),
        **metadata,
        "recordCount": len(records),
        "shards": shards,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def prepare_private_site(
    *,
    public_site: Path = PUBLIC_SITE,
    private_analysis: Path = PRIVATE_OUTPUT,
    destination: Path = PRIVATE_SITE,
    auth_source: Path = AUTH_SOURCE,
    generated_at: str | None = None,
    financial_state_path: Path | None = None,
    validate_public_analysis: bool = True,
) -> Path:
    if validate_public_analysis:
        public_analysis_path = public_site / "data" / "nikkei225-analysis.json"
        public_analysis = _load_json(public_analysis_path, "公開用日経225分析JSON")
        public_errors = validate_analysis(public_analysis, public_only=True)
        if public_analysis.get("distributionMode") != PUBLIC_DISTRIBUTION_MODE:
            public_errors.append("公開成果物に非公開用データが混入しています。")
        if public_errors:
            raise PrivateDeploymentError(" / ".join(dict.fromkeys(public_errors)))

    private_payload = _load_json(private_analysis, "本人限定用日経225分析JSON")
    private_errors = validate_private_analysis(private_payload)
    if private_errors:
        raise PrivateDeploymentError(" / ".join(private_errors))

    if not (public_site / "investment-candidate-app.html").is_file():
        raise PrivateDeploymentError("アプリHTMLが公開成果物にありません。")
    middleware = auth_source / "_middleware.js"
    if not middleware.is_file():
        raise PrivateDeploymentError("Cloudflare本人認証ミドルウェアがありません。")

    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(public_site, destination)
    shutil.copytree(auth_source, destination / "functions")
    target_analysis = destination / "data" / "nikkei225-analysis.json"
    target_analysis.write_text(
        json.dumps(private_payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    if financial_state_path is not None:
        financial_state = _load_json(financial_state_path, "財務データ保管JSON")
        validate_state(financial_state)
        if financial_state.get("generatedAt") != _load_json(public_site / "data" / "latest-candidates.json", "銘柄JSON").get("generatedAt"):
            raise PrivateDeploymentError("財務データ保管JSONと銘柄JSONの生成日時が一致しません。")
        shutil.copy2(financial_state_path, destination / "data" / STATE_PATH.name)

    shard_private_candidates(destination / "data" / "latest-candidates.json")
    shard_private_weekly_predictions(destination / "data" / "weekly-predictions-v1.json")

    marker = {
        "schemaVersion": 1,
        "visibility": "private-auth-required",
        "accessProvider": "cloudflare-pages-password",
        "distributionMode": PRIVATE_CLOUD_DISTRIBUTION_MODE,
        "generatedAt": generated_at
        or datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "restrictedDataPolicy": "confirmation-gated",
    }
    (destination / PRIVATE_MARKER).write_text(
        json.dumps(marker, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    (destination / "_headers").write_text(
        "/*\n"
        "  Cache-Control: private, no-store, max-age=0\n"
        "  X-Robots-Tag: noindex, nofollow, noarchive\n"
        "  Referrer-Policy: no-referrer\n",
        encoding="ascii",
    )
    (destination / "robots.txt").write_text(
        "User-agent: *\nDisallow: /\n",
        encoding="ascii",
    )
    return destination


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Cloudflare Pages合言葉認証版の配布フォルダーを生成"
    )
    parser.add_argument("--public-site", type=Path, default=PUBLIC_SITE)
    parser.add_argument("--private-analysis", type=Path, default=PRIVATE_OUTPUT)
    parser.add_argument("--destination", type=Path, default=PRIVATE_SITE)
    parser.add_argument("--auth-source", type=Path, default=AUTH_SOURCE)
    args = parser.parse_args(argv)
    try:
        destination = prepare_private_site(
            public_site=args.public_site,
            private_analysis=args.private_analysis,
            destination=args.destination,
            auth_source=args.auth_source,
            financial_state_path=STATE_PATH,
        )
    except PrivateDeploymentError as error:
        print(f"ERROR: {error}")
        return 1
    print(f"OK: Cloudflare本人限定版を生成しました: {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
