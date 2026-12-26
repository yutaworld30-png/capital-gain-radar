from __future__ import annotations

import argparse
import json
from pathlib import Path

from market_analysis import PRIVATE_CLOUD_DISTRIBUTION_MODE, validate_analysis
from prepare_cloudflare_private import (
    PRIVATE_MARKER,
    PRIVATE_SITE,
    PUBLIC_SITE,
    validate_private_analysis,
)
from validate_output import validate_price_history_files
from valuation_history import validate_valuation_bundle
from weekly_prediction import WEEKLY_PREDICTION_BUNDLE_KEYS


MAX_CLOUDFLARE_FILE_BYTES = 25 * 1024 * 1024


def _json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def validate_private_site(
    site: Path = PRIVATE_SITE,
    *,
    public_site: Path = PUBLIC_SITE,
    validate_public_analysis: bool = True,
) -> list[str]:
    errors: list[str] = []
    if site.is_dir():
        for path in site.rglob("*"):
            if path.is_file() and path.stat().st_size >= MAX_CLOUDFLARE_FILE_BYTES:
                relative = path.relative_to(site).as_posix()
                size_mib = path.stat().st_size / (1024 * 1024)
                errors.append(
                    f"Cloudflare Pagesの25MiB制限以上のファイルがあります: {relative} ({size_mib:.1f}MiB)"
                )
    try:
        marker = _json(site / PRIVATE_MARKER)
    except (OSError, json.JSONDecodeError) as error:
        errors.append(f"本人限定配布マーカーを読み込めません: {error}")
        marker = {}
    if not isinstance(marker, dict) or (
        marker.get("visibility") != "private-auth-required"
        or marker.get("accessProvider") != "cloudflare-pages-password"
        or marker.get("distributionMode") != PRIVATE_CLOUD_DISTRIBUTION_MODE
    ):
        errors.append("本人限定配布マーカーが不正です。")

    try:
        private_analysis = _json(site / "data" / "nikkei225-analysis.json")
        errors.extend(validate_private_analysis(private_analysis))
    except (OSError, json.JSONDecodeError) as error:
        errors.append(f"本人限定用日経225分析JSONを読み込めません: {error}")

    if validate_public_analysis:
        try:
            public_analysis = _json(public_site / "data" / "nikkei225-analysis.json")
            errors.extend(
                f"公開成果物: {error}"
                for error in validate_analysis(public_analysis, public_only=True)
            )
        except (OSError, json.JSONDecodeError) as error:
            errors.append(f"公開用日経225分析JSONを読み込めません: {error}")

    try:
        candidates = _json(site / "data" / "latest-candidates.json")
        if isinstance(candidates, dict) and candidates.get("valuationHistorySummary"):
            errors.extend(validate_valuation_bundle(site / "data"))
        price_bundle = candidates.get("priceHistoryBundle") if isinstance(candidates, dict) else None
        if isinstance(price_bundle, dict) and price_bundle.get("status") == "available":
            errors.extend(validate_price_history_files(candidates, site))
        bundle = candidates.get("searchUniverseBundle") if isinstance(candidates, dict) else None
        if isinstance(bundle, dict):
            shards = bundle.get("shards")
            if (bundle.get("status") != "available" or bundle.get("schemaVersion") != 1
                    or bundle.get("generatedAt") != candidates.get("generatedAt")
                    or bundle.get("scoreVersion") != candidates.get("scoreVersion")
                    or bundle.get("factorVersion") != candidates.get("factorVersion")
                    or not isinstance(shards, list) or not shards
                    or candidates.get("searchUniverse") != []):
                errors.append("ランキング分割の索引が不正です。")
            else:
                count = 0
                codes: set[str] = set()
                for index, entry in enumerate(shards):
                    expected_url = f"data/search-universe/part-{index:03d}.json"
                    if not isinstance(entry, dict) or entry.get("url") != expected_url:
                        errors.append("ランキング分割のファイル指定が不正です。")
                        break
                    part = _json(site / expected_url)
                    rows = part.get("rows") if isinstance(part, dict) else None
                    if (not isinstance(rows, list) or not rows
                            or part.get("schemaVersion") != 1
                            or any(part.get(key) != candidates.get(key)
                                   for key in ("generatedAt", "scoreVersion", "factorVersion"))
                            or len(rows) != entry.get("rowCount")):
                        errors.append("ランキング分割の内容が不正です。")
                        break
                    count += len(rows)
                    for row in rows:
                        code = str(row.get("code") or "") if isinstance(row, dict) else ""
                        if not code or code in codes:
                            errors.append("ランキング分割に空または重複コードがあります。")
                            break
                        codes.add(code)
                if count != bundle.get("recordCount"):
                    errors.append("ランキング分割の銘柄数が一致しません。")
    except (OSError, json.JSONDecodeError) as error:
        errors.append(f"本人限定用ランキングJSONを読み込めません: {error}")

    weekly_predictions_path = site / "data" / "weekly-predictions-v1.json"
    if weekly_predictions_path.is_file():
        try:
            weekly_predictions = _json(weekly_predictions_path)
            bundle = (
                weekly_predictions.get("recordsBundle")
                if isinstance(weekly_predictions, dict)
                else None
            )
            if bundle is not None:
                shards = bundle.get("shards") if isinstance(bundle, dict) else None
                expected_count = bundle.get("recordCount") if isinstance(bundle, dict) else None
                if (
                    not isinstance(bundle, dict)
                    or bundle.get("status") != "available"
                    or bundle.get("schemaVersion") != 1
                    or any(bundle.get(key) != weekly_predictions.get(key) for key in WEEKLY_PREDICTION_BUNDLE_KEYS)
                    or isinstance(expected_count, bool)
                    or not isinstance(expected_count, int)
                    or expected_count <= 0
                    or weekly_predictions.get("recordCount") != expected_count
                    or not isinstance(shards, list)
                    or not shards
                    or weekly_predictions.get("records") != []
                ):
                    errors.append("週5%予測台帳分割の索引が不正です。")
                else:
                    count = 0
                    prediction_ids: set[str] = set()
                    for index, entry in enumerate(shards):
                        expected_url = f"data/weekly-predictions/part-{index:03d}.json"
                        if not isinstance(entry, dict) or entry.get("url") != expected_url:
                            errors.append("週5%予測台帳分割のファイル指定が不正です。")
                            break
                        part = _json(site / expected_url)
                        records = part.get("records") if isinstance(part, dict) else None
                        if (
                            not isinstance(part, dict)
                            or part.get("schemaVersion") != 1
                            or any(part.get(key) != weekly_predictions.get(key) for key in WEEKLY_PREDICTION_BUNDLE_KEYS)
                            or not isinstance(records, list)
                            or not records
                            or len(records) != entry.get("recordCount")
                        ):
                            errors.append("週5%予測台帳分割の内容が不正です。")
                            break
                        count += len(records)
                        invalid_id = False
                        for record in records:
                            prediction_id = str(record.get("predictionId") or "") if isinstance(record, dict) else ""
                            if not prediction_id or prediction_id in prediction_ids:
                                errors.append("週5%予測台帳分割に空または重複予測IDがあります。")
                                invalid_id = True
                                break
                            prediction_ids.add(prediction_id)
                        if invalid_id:
                            break
                    if count != expected_count:
                        errors.append("週5%予測台帳分割の件数が一致しません。")
        except (OSError, json.JSONDecodeError) as error:
            errors.append(f"本人限定用週5%予測台帳JSONを読み込めません: {error}")

    headers = site / "_headers"
    robots = site / "robots.txt"
    try:
        header_text = headers.read_text(encoding="ascii")
    except OSError:
        header_text = ""
    if "Cache-Control: private, no-store" not in header_text or "X-Robots-Tag: noindex" not in header_text:
        errors.append("本人限定版のキャッシュ・検索除外ヘッダーがありません。")
    try:
        robots_text = robots.read_text(encoding="ascii")
    except OSError:
        robots_text = ""
    if "Disallow: /" not in robots_text:
        errors.append("本人限定版のrobots検索除外設定がありません。")
    if not (site / "investment-candidate-app.html").is_file():
        errors.append("本人限定版のアプリHTMLがありません。")
    middleware = site / "functions" / "_middleware.js"
    try:
        middleware_text = middleware.read_text(encoding="utf-8")
    except OSError:
        middleware_text = ""
    for required in (
        "PRIVATE_APP_PASSWORD",
        "PRIVATE_SESSION_SECRET",
        "PRIVATE_SERVICE_TOKEN",
        "HttpOnly; Secure; SameSite=Strict",
        "crypto.subtle",
        "X-Capital-Radar-Service",
    ):
        if required not in middleware_text:
            errors.append(f"本人認証ミドルウェアの必須要素がありません: {required}")
    return list(dict.fromkeys(errors))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cloudflare本人限定版の漏えい防止検査")
    parser.add_argument("--site", type=Path, default=PRIVATE_SITE)
    parser.add_argument("--public-site", type=Path, default=PUBLIC_SITE)
    args = parser.parse_args(argv)
    errors = validate_private_site(args.site, public_site=args.public_site)
    if errors:
        for error in errors:
            print(f"ERROR: {error}")
        return 1
    print("OK: Cloudflare本人限定版と公開版の分離チェックに合格しました。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
