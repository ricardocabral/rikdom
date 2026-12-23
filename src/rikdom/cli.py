from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import shutil
import sys
import uuid
import zipfile
from datetime import datetime, timezone
from html import escape
from tempfile import TemporaryDirectory
from importlib.resources import as_file, files as resource_files
from pathlib import Path
from typing import Any

from .aggregate import aggregate_portfolio, compute_strategic_bucket_totals
from .analysis_bundle import aggregate_output, capture_aggregate_bundle, replay_export_bundle
from .income import build_income_report
from .activities import CORRECTION_SCHEMA_VERSION, check_financial_contract, correction, effective_activities
from .reconciliation.reports import (
    build_trust_reports,
    write_trust_reports,
)
from .backfill import backfill_cashflows, backfill_exposure
from .export_bundle import (
    ExportBundleError,
    create_export_bundle,
    read_verified_payloads,
    verify_export_bundle,
)
from .funded_ratio import compute_funded_ratios
from .fx import ensure_snapshot_fx_lock
from .market_series import load_market_series
from .journal import (
    DEFAULT_POLICY,
    DEFAULT_ROTATE_BYTES,
    CompactionPolicy,
    compact_snapshots,
    rotate_journal,
    verify_journal,
)
from .migrations import (
    MigrationPlanError,
    apply_migrations,
    format_version,
    parse_version,
    plan_migrations,
)
from .migrations.policy import (
    PolicyMigrationPlanError,
    apply_policy_migrations,
    plan_policy_migrations,
)
from .policy import (
    CURRENT_POLICY_SCHEMA_VERSION,
    validate_policy,
)
from .plugin_engine.errors import PluginEngineError
from .plugin_engine.loader import discover_plugins
from .plugin_engine.pipeline import (
    build_asset_type_catalog_with_warnings,
    run_connector_describe_pipeline,
    run_connector_query_pipeline,
    run_import_pipeline,
    run_output_pipeline,
    run_storage_sync_pipeline,
)
from .import_preflight import build_preflight_report, import_diagnostics
from .reviewed_imports import prepare_reviewed_import, retain_reviewed_import, reviewed_merge_base
from .plugins import (
    MergeCounts,
    build_import_diff,
    merge_activities,
    merge_holdings,
    merge_statement_observations,
    merge_tax_lots,
    merge_import_diagnostics,
    stamp_provenance,
)
from .benchmarks import make_dir_loader
from .performance import (
    compute_performance,
    compute_performance_by_account,
    compute_performance_by_strategic_bucket,
    external_cashflow_currencies,
    performance_period_bounds,
)
from .performance_report import (
    performance_to_dict, load_performance_inputs, protect_report_inputs,
)
from .snapshot import snapshot_from_aggregate
from .storage import append_jsonl, load_json, load_jsonl, save_json
from .validate import (
    CURRENT_SCHEMA_VERSION,
    cross_validate_account_ids,
    validate_fx_provenance,
    validate_portfolio,
)


DEFAULT_DATA_DIR = "data"
DEFAULT_OUT_ROOT = "out"

DEFAULT_PORTFOLIO_PATH = f"{DEFAULT_DATA_DIR}/portfolio.json"
DEFAULT_SNAPSHOTS_PATH = f"{DEFAULT_DATA_DIR}/snapshots.jsonl"
DEFAULT_FX_HISTORY_PATH = f"{DEFAULT_DATA_DIR}/fx_rates.jsonl"
DEFAULT_IMPORT_LOG = f"{DEFAULT_DATA_DIR}/import_log.jsonl"
DEFAULT_REGISTRY_PATH = f"{DEFAULT_DATA_DIR}/portfolio_registry.json"

SAMPLE_PORTFOLIO_PATH = "data-sample/portfolio.json"
SAMPLE_SNAPSHOTS_PATH = "data-sample/snapshots.jsonl"
SAMPLE_FX_HISTORY_PATH = "data-sample/fx_rates.jsonl"
DEFAULT_WORKSPACE_PORTFOLIOS = ("main", "paper", "retirement")

_PORTFOLIO_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")


def _validate_portfolio_name(name: str) -> str:
    if not isinstance(name, str) or not name:
        raise ValueError("Portfolio name must be a non-empty string")
    if (
        not _PORTFOLIO_NAME_PATTERN.fullmatch(name)
        or ".." in name
        or "/" in name
        or "\\" in name
    ):
        raise ValueError(
            f"Invalid portfolio name '{name}': must not contain path separators, "
            "'..', or leading dots/dashes"
        )
    return name


def _now_iso() -> str:
    return (
        datetime.now(tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _default_workspace_paths(data_dir: str, out_root: str) -> dict[str, str]:
    data_root = Path(data_dir)
    out_path = Path(out_root)
    return {
        "portfolio": str(data_root / "portfolio.json"),
        "snapshots": str(data_root / "snapshots.jsonl"),
        "fx_history": str(data_root / "fx_rates.jsonl"),
        "import_log": str(data_root / "import_log.jsonl"),
        "registry": str(data_root / "portfolio_registry.json"),
        "out": str(out_path / "dashboard.html"),
        "out_dir": str(out_path / "reports"),
        "db_path": str(out_path / "rikdom.duckdb"),
    }


def _portfolio_workspace_paths(
    portfolio_name: str, data_dir: str, out_root: str
) -> dict[str, str]:
    _validate_portfolio_name(portfolio_name)
    scoped_data = Path(data_dir) / "portfolios" / portfolio_name
    scoped_out = Path(out_root) / portfolio_name
    return {
        "portfolio": str(scoped_data / "portfolio.json"),
        "snapshots": str(scoped_data / "snapshots.jsonl"),
        "fx_history": str(scoped_data / "fx_rates.jsonl"),
        "import_log": str(scoped_data / "import_log.jsonl"),
        "out": str(scoped_out / "dashboard.html"),
        "out_dir": str(Path(out_root) / "reports" / portfolio_name),
        "db_path": str(scoped_out / "rikdom.duckdb"),
    }


class _StoreExplicitAction(argparse.Action):
    """Store an argparse value and record that the user provided it."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        setattr(namespace, f"_{self.dest}_explicit", True)


def _parse_csv_names(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _registry_entries(registry_payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    raw_entries = registry_payload.get("portfolios")
    if not isinstance(raw_entries, list):
        return entries
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if isinstance(name, str) and name.strip():
            entries[name] = item
    return entries


def _load_portfolio_registry(registry_path: str) -> dict[str, Any]:
    payload = load_json(registry_path)
    if not isinstance(payload, dict):
        raise ValueError(
            f"Invalid registry format in {registry_path}: expected JSON object"
        )
    return payload


def _workspace_entry_for(registry_path: str, portfolio_name: str) -> dict[str, Any]:
    registry_payload = _load_portfolio_registry(registry_path)
    entries = _registry_entries(registry_payload)
    entry = entries.get(portfolio_name)
    if entry is None:
        known = ", ".join(sorted(entries.keys())) or "(none)"
        raise ValueError(
            f"Portfolio '{portfolio_name}' not found in registry {registry_path}. Known: {known}"
        )
    return entry


def _resolve_workspace_args(args: argparse.Namespace) -> None:
    data_dir = getattr(args, "data_dir", None) or DEFAULT_DATA_DIR
    out_root = getattr(args, "out_root", None) or DEFAULT_OUT_ROOT
    defaults = _default_workspace_paths(data_dir, out_root)

    if hasattr(args, "data_dir"):
        args.data_dir = data_dir
    if hasattr(args, "out_root"):
        args.out_root = out_root
    if hasattr(args, "registry") and getattr(args, "registry", None) is None:
        args.registry = defaults["registry"]

    selected_name = getattr(args, "portfolio_name", None)
    selected_defaults: dict[str, str] = {}
    if isinstance(selected_name, str) and selected_name:
        registry_path = getattr(args, "registry", defaults["registry"])
        entry = _workspace_entry_for(registry_path, selected_name)
        selected_defaults = _portfolio_workspace_paths(
            selected_name, data_dir, out_root
        )
        for key in ("portfolio", "snapshots", "fx_history", "import_log"):
            candidate = entry.get(key)
            if isinstance(candidate, str) and candidate.strip():
                selected_defaults[key] = candidate

    resolved_defaults = {**defaults, **selected_defaults}
    for field_name, field_value in resolved_defaults.items():
        if hasattr(args, field_name) and getattr(args, field_name) is None:
            setattr(args, field_name, field_value)


def _bootstrap_default_file(path: str, default_path: str, sample_path: str) -> None:
    if path != default_path:
        return
    _copy_if_missing(path, sample_path)


def _copy_if_missing(path: str, sample_path: str) -> bool:
    target = Path(path)
    if target.exists():
        return False

    sample = Path(sample_path)
    if not sample.exists():
        return False

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(sample.read_bytes())
    return True


def _bootstrap_default_workspace(args: argparse.Namespace) -> None:
    data_dir = getattr(args, "data_dir", DEFAULT_DATA_DIR)
    out_root = getattr(args, "out_root", DEFAULT_OUT_ROOT)
    defaults = _default_workspace_paths(data_dir, out_root)
    selected_name = getattr(args, "portfolio_name", None)
    if isinstance(selected_name, str) and selected_name:
        defaults = {
            **defaults,
            **_portfolio_workspace_paths(selected_name, data_dir, out_root),
        }

    portfolio_path = getattr(args, "portfolio", None)
    if isinstance(portfolio_path, str):
        _bootstrap_default_file(
            portfolio_path, defaults["portfolio"], SAMPLE_PORTFOLIO_PATH
        )

    snapshots_path = getattr(args, "snapshots", None)
    if isinstance(snapshots_path, str):
        _bootstrap_default_file(
            snapshots_path, defaults["snapshots"], SAMPLE_SNAPSHOTS_PATH
        )

    fx_history_path = getattr(args, "fx_history", None)
    if isinstance(fx_history_path, str):
        _bootstrap_default_file(
            fx_history_path, defaults["fx_history"], SAMPLE_FX_HISTORY_PATH
        )


def cmd_market_series(args: argparse.Namespace) -> int:
    result = load_market_series(args.input).lookup(
        args.series, as_of=args.as_of, max_age_seconds=args.max_age_seconds,
        retrieved_before=args.retrieved_before,
    )
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False))
    return 0


def cmd_enrichment(args: argparse.Namespace) -> int:
    from .market_series import _unique_object, _reject_constant
    from .plugin_engine.pipeline import run_enrichment_pipeline

    try:
        with Path(args.request).open(encoding='utf-8') as source:
            request = json.load(source, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        result = run_enrichment_pipeline(args.plugin, args.plugins_dir, request)
    except (OSError, ValueError, PluginEngineError) as exc:
        print(f'Enrichment failed: {exc}', file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


def cmd_connector(args: argparse.Namespace) -> int:
    try:
        if args.connector_command == "describe":
            result = run_connector_describe_pipeline(args.plugin, args.plugins_dir)
        else:
            try:
                params = json.loads(args.params)
            except json.JSONDecodeError:
                raise PluginEngineError("Connector --params must be a valid JSON object") from None
            result = run_connector_query_pipeline(
                args.plugin, args.plugins_dir, args.operation, params
            )
    except (PluginEngineError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    portfolio = load_json(args.portfolio)
    errors = validate_portfolio(portfolio)

    warnings: list[str] = []
    warnings.extend(validate_fx_provenance(portfolio))
    policy_path = getattr(args, "policy", None)
    if isinstance(policy_path, str) and policy_path:
        policy = load_json(policy_path)
        cross_errors, cross_warnings = cross_validate_account_ids(portfolio, policy)
        errors.extend(cross_errors)
        warnings.extend(cross_warnings)

    if errors:
        print("Validation failed:")
        for err in errors:
            print(f"- {err}")
        for warn in warnings:
            print(f"- (warn) {warn}")
        return 1

    if warnings:
        print("Portfolio structure is valid (with warnings):")
        for warn in warnings:
            print(f"- {warn}")
    else:
        print("Portfolio structure is valid")
    return 0


def cmd_aggregate(args: argparse.Namespace) -> int:
    portfolio = load_json(args.portfolio)
    aggregate_timestamp = _now_iso()
    fx_lock, fx_warnings = ensure_snapshot_fx_lock(
        portfolio,
        fx_history_path=args.fx_history,
        snapshot_timestamp=aggregate_timestamp,
        auto_ingest=False,
    )
    strict = bool(getattr(args, "strict_quality", False))
    output = aggregate_output(
        portfolio, strict=strict, fx_lock=fx_lock, fx_warnings=fx_warnings,
        include_trust=bool(getattr(args, "include_trust", False)),
    )
    # aggregate/1.0.0 captures the compact result; trust is stdout-only evidence.
    trust = output.pop("trust", None)
    bundle = getattr(args, "bundle", None)
    if bundle and not output["errors"]:
        for source in (args.portfolio, args.fx_history):
            if source and _is_same_path(Path(bundle), Path(source)):
                raise ExportBundleError("Refusing to overwrite analysis input with bundle")
        capture_aggregate_bundle(
            bundle, portfolio=portfolio, strict=strict, fx_lock=fx_lock,
            fx_warnings=fx_warnings, result=output, created_at=aggregate_timestamp,
        )
    if trust is not None:
        output["trust"] = trust
    print(json.dumps(output, indent=2, ensure_ascii=False))
    if output["errors"]:
        print("Data quality check failed in strict mode", file=sys.stderr)
        return 1
    return 0


def _portfolio_id(portfolio: dict[str, Any]) -> str:
    settings = portfolio.get("settings")
    if isinstance(settings, dict):
        pid = settings.get("portfolio_id") or settings.get("name")
        if isinstance(pid, str) and pid.strip():
            return pid.strip()
    pid = portfolio.get("id")
    if isinstance(pid, str) and pid.strip():
        return pid.strip()
    return "portfolio"


def cmd_reconcile(args: argparse.Namespace) -> int:
    portfolio = load_json(args.portfolio)
    generated_at = _now_iso()
    fx_lock, fx_warnings = ensure_snapshot_fx_lock(
        portfolio,
        fx_history_path=args.fx_history,
        snapshot_timestamp=generated_at,
        auto_ingest=False,
    )
    result = aggregate_portfolio(
        portfolio,
        strict=bool(getattr(args, "strict_quality", False)),
        fx_rates_to_base=fx_lock.get("rates_to_base"),
    )
    result.warnings.extend(fx_warnings)

    pid = _portfolio_id(portfolio)
    out_dir = Path(getattr(args, "out_dir", None) or Path(args.out_root) / "reports")
    out_dir.mkdir(parents=True, exist_ok=True)

    result.fx_lock = fx_lock
    reports = build_trust_reports(result, portfolio_id=pid, generated_at=generated_at)
    artifacts = write_trust_reports(reports, out_dir, format=getattr(args, "format", "both"))
    written = [artifact["path"] for artifact in artifacts]
    recon_json = reports["reconciliation"]

    summary = recon_json["summary"]
    print(
        f"Reconciliation: {summary['total']} findings "
        f"(errors: {summary['error_count']}, "
        f"warnings: {summary['warning_count']}, "
        f"info: {summary['info_count']})"
    )
    for path in written:
        print(f"- wrote {path}")

    if result.errors:
        print("Data quality check failed in strict mode", file=sys.stderr)
        return 1
    return 0


def _income_markdown(report: dict[str, Any]) -> str:
    def cell(value: Any) -> str:
        if value is None:
            return "Unavailable"
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        return escape(str(value), quote=False).replace("|", "\\|").replace("\n", " ")

    lines = ["# Received income", "", report["date_convention"], "",
             f"Start: {report['start'] or 'unbounded'}; end: {report['end'] or 'unbounded'}.", ""]
    for title, key in (("Monthly", "monthly"), ("Yearly", "yearly")):
        lines.extend([f"## {title}", "",
                      "Each amount shows its complete total, or its known subtotal and unavailable event count.", "",
                      "| Period | Currency | Events | Gross | Withholding | Fees | Net |",
                      "| --- | --- | ---: | ---: | ---: | ---: | ---: |"])
        for bucket in report[key]:
            values = []
            for metric in ("gross", "withholding", "fees", "net"):
                value = bucket[metric]
                values.append(cell(value['total']) if value['total'] is not None else
                              f"Unavailable (known {value['known_subtotal']}; missing {value['unavailable_count']})")
            lines.append("| " + " | ".join([bucket['period'], bucket['currency'], str(bucket['event_count']), *values]) + " |")
        if not report[key]:
            lines.extend(["", "No received income in the selected period."])
        lines.append("")
    lines.extend(["## Events", "", "| Date | Activity | Type | Currency | Gross | Withholding | Fees | Net |",
                  "| --- | --- | --- | --- | ---: | ---: | ---: | ---: |"])
    for row in report['events']:
        lines.append("| " + " | ".join(cell(row[key]) for key in
                     ('date', 'activity_id', 'event_type', 'currency', 'gross', 'withholding', 'fees', 'net')) + " |")
    planning = report.get('planning')
    if planning is not None:
        lines.extend(["", "## Announced income", "",
                      "Announcements are entitlements, not received cash or realized returns.", "",
                      "| ID | Revision | Status | Scope | Payment date | Currency | Basis | Expected amount | Source | Reason |",
                      "| --- | ---: | --- | --- | --- | --- | --- | ---: | --- | --- |"])
        for row in planning['announced']:
            lines.append("| " + " | ".join(cell(row.get(key)) for key in
                         ('id', 'revision', 'status', 'scope', 'payment_date', 'currency', 'amount_basis', 'expected_amount', 'source', 'reason')) + " |")
        lines.extend(["", "## Scenario estimates", "",
                      "Estimates never enter actual balances, received totals, or realized returns.", "",
                      "| ID | Scenario | Scope | Payment date | Currency | Basis | Estimated amount | Source | Assumptions |",
                      "| --- | --- | --- | --- | --- | --- | ---: | --- | --- |"])
        for row in planning['estimates']:
            lines.append("| " + " | ".join(cell(row.get(key)) for key in
                         ('id', 'scenario', 'scope', 'payment_date', 'currency', 'amount_basis', 'estimated_amount', 'source', 'assumptions')) + " |")
        lines.extend(["", "## Payment reconciliation", "",
                      "Only reviewed links establish matches. Unlinked payments do not prove a broker delay.", "",
                      "| Announcement | Status | Scope | Currency | Basis | Expected | Received | Activities | Reason |",
                      "| --- | --- | --- | --- | --- | ---: | ---: | --- | --- |"])
        for row in planning['reconciliation']:
            lines.append("| " + " | ".join(cell(row.get(key)) for key in
                         ('announcement_id', 'status', 'scope', 'currency', 'amount_basis', 'expected_amount',
                          'received_amount', 'activity_ids', 'reason')) + " |")
        lines.extend(["", "## Yield on cost", "",
                      "Received income divided by the declared cost basis for the explicit period; not annualized.",
                      "Gross and net income use their declared basis. Unavailable inputs never become zero.", "",
                      "| ID | Scope | Method | Period | Currency | Basis | Cost basis | Received | Yield | Income source | Coverage | Cost evidence | Reason |",
                      "| --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | --- | --- | --- | --- |"])
        for row in planning['yield_on_cost']:
            period = row['period']
            values = [row['id'], row['scope'], row['method'], f"{period['start']} to {period['end']}",
                      row['currency'], row['amount_basis'], row['cost_basis'], row['received_amount'],
                      format(row['ratio'], '.2%') if row['ratio'] is not None else None,
                      row['income_source_system'], row['coverage'], row['source'], row['reason']]
            lines.append("| " + " | ".join(cell(value) for value in values) + " |")
        if planning['diagnostics']:
            lines.extend(["", "## Planning diagnostics", ""])
            lines.extend(f"- {cell(item['id'])}: {cell(item['message'])}" for item in planning['diagnostics'])
    lines.extend(["", "## Limitations", "", *[f"- {item}" for item in report['limitations']], "", "## Diagnostics", ""])
    lines.extend(f"- {cell(item['activity_id'])}: {cell(item['message'])}" for item in report['diagnostics'])
    if not report['diagnostics']:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def cmd_income(args: argparse.Namespace) -> int:
    plan_path = getattr(args, 'income_plan', None)
    plan = load_json(plan_path) if plan_path else None
    if plan_path and not isinstance(plan, dict):
        raise ValueError('Income plan must be a versioned JSON object')
    report = build_income_report(load_json(args.portfolio), start=args.start, end=args.end, income_plan=plan)
    encoded = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    out_dir = Path(args.out_dir)
    artifacts = {}
    if args.format in ("json", "both"):
        artifacts[out_dir / "income.json"] = encoded
    if args.format in ("markdown", "both"):
        artifacts[out_dir / "income.md"] = _income_markdown(report)
    inputs = {Path(args.portfolio).resolve()}
    if plan_path:
        inputs.add(Path(plan_path).resolve())
    if any(path.resolve() in inputs or (path.exists() and any(path.samefile(source) for source in inputs))
           for path in artifacts):
        raise ValueError("Income artifact would overwrite a portfolio or plan input")
    if len(artifacts) == 2:
        json_path, markdown_path = artifacts
        if (json_path.resolve() == markdown_path.resolve()
                or (json_path.exists() and markdown_path.exists() and json_path.samefile(markdown_path))):
            raise ValueError("Income JSON and Markdown artifacts must use distinct files")
    out_dir.mkdir(parents=True, exist_ok=True)
    for path, content in artifacts.items():
        path.write_text(content, encoding="utf-8")
    print(encoded, end="")
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    portfolio = load_json(args.portfolio)
    check_financial_contract(portfolio)
    snapshot_timestamp = args.timestamp or _now_iso()
    provider = getattr(args, "fx_provider", None)
    fetcher = None
    if provider and not getattr(args, "no_fx_auto_ingest", False):
        def fetcher(**params):
            return run_connector_query_pipeline(provider, getattr(args, "plugins_dir", "plugins"), "daily-rates", params)["data"]
    fx_lock, fx_warnings = ensure_snapshot_fx_lock(
        portfolio,
        fx_history_path=args.fx_history,
        snapshot_timestamp=snapshot_timestamp,
        auto_ingest=fetcher is not None,
        fetcher=fetcher,
    )
    result = aggregate_portfolio(
        portfolio,
        strict=bool(getattr(args, "strict_quality", False)),
        fx_rates_to_base=fx_lock.get("rates_to_base"),
    )
    result.fx_lock = fx_lock
    result.warnings.extend(fx_warnings)
    if result.errors:
        print("Data quality check failed in strict mode:", file=sys.stderr)
        for err in result.errors:
            print(f"- {err}", file=sys.stderr)
        return 1

    policy_path = getattr(args, "policy", None)
    if policy_path:
        try:
            policy = load_json(policy_path)
        except FileNotFoundError:
            policy = None
            result.warnings.append(
                f"--policy file not found at {policy_path}; "
                "by_strategic_bucket not stamped"
            )
        if policy:
            result.by_strategic_bucket = compute_strategic_bucket_totals(result, policy)
    snap = snapshot_from_aggregate(result, timestamp=snapshot_timestamp)
    rotate_bytes = getattr(args, "rotate_bytes", 0) or 0
    if rotate_bytes > 0:
        archived = rotate_journal(args.snapshots, max_bytes=rotate_bytes)
        if archived is not None:
            print(f"Rotated journal: {archived}")
    append_jsonl(args.snapshots, snap)
    print(f"Snapshot appended to {args.snapshots}")
    if result.warnings:
        print("Warnings:")
        for warning in result.warnings:
            print(f"- {warning}")
    return 0


def cmd_performance(args: argparse.Namespace) -> int:
    if any(getattr(args, name, None) for name in ('historical_valuations', 'profit_basis')) and getattr(args, 'by', 'portfolio') != 'portfolio':
        print('--historical-valuations and --profit-basis support --by portfolio only', file=sys.stderr)
        return 1
    evidence_path = getattr(args, "flow_valuations", None)
    if evidence_path and getattr(args, "by", "portfolio") not in (None, "portfolio"):
        print("--flow-valuations supports --by portfolio only", file=sys.stderr)
        return 1
    portfolio = load_json(args.portfolio)
    check_financial_contract(portfolio)
    historical_fx_path = getattr(args, "historical_fx", None)
    if historical_fx_path and getattr(args, "by", None) == "instrument":
        print("--historical-fx does not apply to native-currency --by instrument returns", file=sys.stderr)
        return 1
    if getattr(args, "by", None) == "instrument":
        return cmd_instrument_performance(args, portfolio)
    if getattr(args, "instrument", None) or getattr(args, "terminal_value", None) is not None:
        print("--instrument and --terminal-value require --by instrument", file=sys.stderr)
        return 1
    snapshots = load_jsonl(args.snapshots)
    base_currency = _portfolio_base_currency(portfolio)
    try:
        calculation_inputs = load_performance_inputs(vars(args), base_currency=base_currency)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    historical_fx = calculation_inputs['historical_fx']
    flow_evidence = calculation_inputs['flow_valuations']
    valuation_replay = calculation_inputs['valuation_replay']
    if valuation_replay is not None:
        snapshots = valuation_replay['snapshots']

    activities = effective_activities(portfolio.get("activities") or [])
    if not isinstance(activities, list):
        activities = []

    period_start, period_end = performance_period_bounds(
        snapshots,
        since=getattr(args, "since", None),
        until=getattr(args, "until", None),
    )

    fx_lock, fx_warnings = {}, []
    if historical_fx is None:
        fx_lock, fx_warnings = ensure_snapshot_fx_lock(
            portfolio,
            fx_history_path=args.fx_history,
            snapshot_timestamp=getattr(args, "analysis_as_of", None) or _now_iso(),
            auto_ingest=False,
            extra_quote_currencies=external_cashflow_currencies(
                activities,
                base_currency,
                period_start=period_start,
                period_end=period_end,
                include_internal_transfers=getattr(args, "by", None) in ("account", "strategic_bucket"),
            ),
        )

    policy: dict[str, Any] | None = None
    policy_path = getattr(args, "policy", None)
    if policy_path:
        policy = load_json(policy_path)

    benchmark_loader = None
    if policy is not None:
        benchmark_loader = make_dir_loader(args.benchmarks_dir)

    result = compute_performance(
        snapshots,
        activities,
        base_currency=base_currency,
        fx_rates_to_base=fx_lock.get("rates_to_base")
        if isinstance(fx_lock, dict)
        else None,
        since=getattr(args, "since", None),
        until=getattr(args, "until", None),
        policy=policy,
        benchmark_loader=benchmark_loader,
        flow_valuations=flow_evidence,
        historical_fx=historical_fx,
    )
    result.warnings.extend(fx_warnings)

    output = performance_to_dict(
        result, portfolio=portfolio, profit_basis=calculation_inputs['profit_basis'],
        historical_fx=historical_fx, valuation_replay=valuation_replay,
    )

    from .performance_periods import compute_calendar_performance
    output['calendar_performance'] = compute_calendar_performance(
        snapshots, activities, base_currency=base_currency,
        since=getattr(args, 'since', None), until=getattr(args, 'until', None),
        fx_rates_to_base=fx_lock.get('rates_to_base'), historical_fx=historical_fx,
        flow_valuations=flow_evidence, valuation_replay=valuation_replay,
        policy=policy, benchmark_loader=benchmark_loader,
    ) if getattr(args, 'by', 'portfolio') == 'portfolio' else {
        'status': 'unavailable_for_scope', 'scope': getattr(args, 'by', None),
        'monthly': [], 'yearly': [],
        'warnings': ['Calendar performance supports portfolio scope only'],
    }

    by = getattr(args, "by", None)
    if by == "strategic_bucket":
        if policy is None:
            output["warnings"] = list(output["warnings"]) + [
                "--by strategic_bucket requires --policy"
            ]
        else:
            per_bucket, top_warnings = compute_performance_by_strategic_bucket(
                snapshots,
                activities,
                base_currency=base_currency,
                portfolio=portfolio,
                policy=policy,
                fx_rates_to_base=fx_lock.get("rates_to_base")
                if isinstance(fx_lock, dict)
                else None,
                historical_fx=historical_fx,
                since=getattr(args, "since", None),
                until=getattr(args, "until", None),
            )
            output["by_strategic_bucket"] = [
                {
                    "bucket_key": bp.bucket_key,
                    "start_value_base": bp.start_value_base,
                    "end_value_base": bp.end_value_base,
                    "net_external_cashflow_base": bp.net_external_cashflow_base,
                    "twr_pct": bp.twr_pct,
                    "twr_method": "modified_dietz" if bp.twr_pct is not None else "unavailable",
                    "twr_return_basis": "period",
                    "mwr_method": "xirr",
                    "mwr_return_basis": "annualized_365_day",
                    "twr_fallback_reason": "Explicit flow valuations support portfolio scope only; scope uses Modified Dietz approximation",
                    "mwr_pct": bp.mwr_pct,
                    "cashflow_count": bp.cashflow_count,
                    "warnings": bp.warnings,
                    "fx_status": bp.fx_status,
                    "fx_evidence": bp.fx_evidence,
                }
                for bp in per_bucket
            ]
            if top_warnings:
                output["warnings"] = list(output["warnings"]) + top_warnings
    if by == "account":
        per_account, top_warnings = compute_performance_by_account(
            snapshots,
            activities,
            base_currency=base_currency,
            fx_rates_to_base=fx_lock.get("rates_to_base")
            if isinstance(fx_lock, dict)
            else None,
            historical_fx=historical_fx,
            since=getattr(args, "since", None),
            until=getattr(args, "until", None),
        )
        output["by_account"] = [
            {
                "account_id": ap.account_id,
                "start_value_base": ap.start_value_base,
                "end_value_base": ap.end_value_base,
                "net_external_cashflow_base": ap.net_external_cashflow_base,
                "twr_pct": ap.twr_pct,
                "twr_method": "modified_dietz" if ap.twr_pct is not None else "unavailable",
                "twr_return_basis": "period",
                "mwr_method": "xirr",
                "mwr_return_basis": "annualized_365_day",
                "twr_fallback_reason": "Explicit flow valuations support portfolio scope only; scope uses Modified Dietz approximation",
                "mwr_pct": ap.mwr_pct,
                "cashflow_count": ap.cashflow_count,
                "warnings": ap.warnings,
                "fx_status": ap.fx_status,
                "fx_evidence": ap.fx_evidence,
            }
            for ap in per_account
        ]
        if top_warnings:
            output["warnings"] = list(output["warnings"]) + top_warnings

    print(json.dumps(output, indent=2, ensure_ascii=False, allow_nan=False))
    return 0


def cmd_instrument_performance(args: argparse.Namespace, portfolio: dict[str, Any]) -> int:
    from .instrument_performance import compute_instrument_performance

    instrument = getattr(args, "instrument", None)
    terminal_value = getattr(args, "terminal_value", None)
    until = getattr(args, "until", None)
    if getattr(args, "since", None):
        print("--by instrument measures return since acquisition; --since is unsupported", file=sys.stderr)
        return 1
    if terminal_value is not None and (not instrument or not until):
        print("--terminal-value requires --instrument and --until", file=sys.stderr)
        return 1

    holdings = [h for h in portfolio.get("holdings", []) if isinstance(h, dict)]
    if instrument:
        matches = [h for h in holdings if h.get("id") == instrument]
        if not matches:
            matches = [
                h for h in holdings
                if str((h.get("identifiers") or {}).get("ticker", "")).upper() == instrument.upper()
            ]
            if len(matches) > 1:
                active = [h for h in matches if (h.get("quantity") or 0) > 0]
                if len(active) == 1:
                    matches = active
        if len(matches) != 1:
            print(
                f"Instrument '{instrument}' matched {len(matches)} holdings; use a unique holding id",
                file=sys.stderr,
            )
            return 1
        holdings = matches
    else:
        event_holding_ids = {
            a.get("holding_id") for a in portfolio.get("activities", [])
            if isinstance(a, dict)
        }
        holdings = [
            h for h in holdings
            if (h.get("quantity") or 0) > 0
            or ((h.get("market_value") or {}).get("amount") or 0) > 0
            or h.get("id") in event_holding_ids
        ]

    try:
        results = [
            compute_instrument_performance(
                portfolio, h["id"], until=until,
                terminal_value=terminal_value, terminal_at=until if terminal_value is not None else None,
            )
            for h in holdings
        ]
    except (ValueError, KeyError) as exc:
        print(f"Instrument performance failed: {exc}", file=sys.stderr)
        return 1
    warnings = []
    if getattr(args, "policy", None):
        warnings.append("Portfolio policy benchmarks are not applied to per-instrument cashflows")
    print(json.dumps({"by_instrument": results, "warnings": warnings}, indent=2, ensure_ascii=False))
    return 0


def cmd_funded_ratio(args: argparse.Namespace) -> int:
    portfolio = load_json(args.portfolio)
    policy = load_json(args.policy)
    policy_errors = validate_policy(policy)
    if policy_errors:
        print("Policy validation failed:", file=sys.stderr)
        for err in policy_errors:
            print(f"- {err}", file=sys.stderr)
        return 1

    as_of = getattr(args, "as_of", None) or _now_iso()[:10]
    fx_lock, fx_warnings = ensure_snapshot_fx_lock(
        portfolio,
        fx_history_path=args.fx_history,
        snapshot_timestamp=f"{as_of}T00:00:00Z" if len(as_of) == 10 else as_of,
        auto_ingest=False,
        extra_quote_currencies=policy_money_currencies_for_funded_ratio(
            policy, _portfolio_base_currency(portfolio)
        ),
    )
    aggregate = aggregate_portfolio(
        portfolio,
        strict=bool(getattr(args, "strict_quality", False)),
        fx_rates_to_base=fx_lock.get("rates_to_base")
        if isinstance(fx_lock, dict)
        else None,
    )
    if aggregate.errors:
        print("Data quality check failed in strict mode:", file=sys.stderr)
        for err in aggregate.errors:
            print(f"- {err}", file=sys.stderr)
        return 1

    result = compute_funded_ratios(
        aggregate.total_value_base,
        policy,
        by_account=aggregate.by_account,
        base_currency=aggregate.base_currency,
        fx_rates_to_base=fx_lock.get("rates_to_base")
        if isinstance(fx_lock, dict)
        else None,
        as_of=as_of,
    )
    warnings = list(aggregate.warnings) + list(fx_warnings) + list(result.warnings)
    output = {
        "base_currency": result.base_currency,
        "as_of": result.as_of,
        "portfolio_value_base": result.portfolio_value_base,
        "warnings": warnings,
        "objectives": [
            {
                "objective_id": item.objective_id,
                "label": item.label,
                "kind": item.kind,
                "priority": item.priority,
                "target_date": item.target_date,
                "horizon_years": item.horizon_years,
                "target_amount_today_base": item.target_amount_today_base,
                "projected_value_base": item.projected_value_base,
                "ratio": item.ratio,
                "shortfall_base": item.shortfall_base,
                "current_value_base": item.current_value_base,
                "net_annual_contribution_base": item.net_annual_contribution_base,
                "expected_real_return_pct": item.expected_real_return_pct,
                "warnings": item.warnings,
            }
            for item in result.results
        ],
    }
    print(json.dumps(output, indent=2, ensure_ascii=False))
    return 0


def _portfolio_base_currency(portfolio: dict[str, Any]) -> str:
    settings = portfolio.get("settings") if isinstance(portfolio, dict) else None
    if isinstance(settings, dict):
        raw = settings.get("base_currency")
        if isinstance(raw, str) and raw.strip():
            return raw.strip().upper()
    raise ValueError("settings.base_currency is required")


def policy_money_currencies_for_funded_ratio(
    policy: dict[str, Any], base_currency: str
) -> list[str]:
    """Return non-base Money currencies consumed by funded-ratio calculations."""

    base = base_currency.strip().upper()
    currencies: set[str] = set()

    def add_money(money: Any) -> None:
        if not isinstance(money, dict):
            return
        currency = money.get("currency")
        amount = money.get("amount")
        if not isinstance(amount, (int, float)) or isinstance(amount, bool):
            return
        if not isinstance(currency, str):
            return
        code = currency.strip().upper()
        if len(code) == 3 and code != base:
            currencies.add(code)

    objectives = policy.get("objectives") if isinstance(policy, dict) else None
    if isinstance(objectives, list):
        for objective in objectives:
            if isinstance(objective, dict):
                add_money(objective.get("target_amount"))

    cashflow_policy = (
        policy.get("cashflow_policy") if isinstance(policy, dict) else None
    )
    if isinstance(cashflow_policy, dict):
        for key in ("contributions", "withdrawals"):
            items = cashflow_policy.get(key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        add_money(item.get("amount"))

    assumptions = (
        policy.get("retirement_assumptions") if isinstance(policy, dict) else None
    )
    if isinstance(assumptions, dict):
        add_money(assumptions.get("desired_annual_spending"))
        pension = assumptions.get("social_security_or_pension")
        if isinstance(pension, list):
            for item in pension:
                if isinstance(item, dict):
                    add_money(item.get("expected_monthly"))

    spending_plan = policy.get("spending_plan") if isinstance(policy, dict) else None
    if isinstance(spending_plan, dict):
        for key in ("essentials", "discretionary", "healthcare"):
            line = spending_plan.get(key)
            if isinstance(line, dict):
                add_money(line.get("annual_amount"))

    guardrails = policy.get("guardrails") if isinstance(policy, dict) else None
    emergency = (
        guardrails.get("emergency_fund_floor") if isinstance(guardrails, dict) else None
    )
    if isinstance(emergency, dict):
        add_money(emergency.get("amount"))

    return sorted(currencies)


def cmd_viz(args: argparse.Namespace) -> int:
    snapshots_path = args.snapshots
    temp_dir: TemporaryDirectory[str] | None = None

    if args.include_current and getattr(args, 'historical_valuations', None):
        print('--include-current cannot be combined with explicit --historical-valuations', file=sys.stderr)
        return 1
    if args.include_current:
        portfolio = load_json(args.portfolio)
        snapshots = load_jsonl(args.snapshots)
        current_timestamp = _now_iso()
        fx_lock, _fx_warnings = ensure_snapshot_fx_lock(
            portfolio,
            fx_history_path=args.fx_history,
            snapshot_timestamp=current_timestamp,
            auto_ingest=False,
        )
        aggregate = aggregate_portfolio(
            portfolio,
            fx_rates_to_base=fx_lock.get("rates_to_base"),
        )
        aggregate.fx_lock = fx_lock
        snapshots = snapshots + [snapshot_from_aggregate(aggregate)]

        temp_dir = TemporaryDirectory()
        temp_snapshots = Path(temp_dir.name) / "snapshots.with-current.jsonl"
        temp_snapshots.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in snapshots),
            encoding="utf-8",
        )
        snapshots_path = str(temp_snapshots)

    output_dir = str(Path(args.out).resolve().parent)
    plugin_name = getattr(args, "plugin", None) or "quarto-portfolio-report"
    plugins_dir = getattr(args, "plugins_dir", None) or "plugins"
    report_options = {name: getattr(args, name, None) for name in (
        'historical_fx', 'flow_valuations', 'historical_valuations', 'profit_basis',
        'policy', 'since', 'until',
    ) if getattr(args, name, None) is not None}
    if getattr(args, '_fx_history_explicit', False) or getattr(args, 'command', None) == 'viz':
        preferences = load_json(args.portfolio).get('extensions', {}).get('rikdom_report', {})
        embedded_performance = preferences.get('performance') if isinstance(preferences, dict) else None
        embedded_fx = isinstance(embedded_performance, dict) and 'fx_history_path' in embedded_performance
        if getattr(args, '_fx_history_explicit', False) or not embedded_fx:
            report_options['fx_history'] = args.fx_history
    if report_options.get('policy') or getattr(args, '_benchmarks_dir_explicit', False):
        report_options['benchmarks_dir'] = getattr(args, 'benchmarks_dir', 'data/benchmarks')
    if plugin_name == 'assetfeed-attention':
        # viz copies the HTML to --out after rendering, so the plugin checks that
        # path against the original inputs before it writes anything.
        report_options.update(dashboard_path=args.out, source_inputs=[args.snapshots, args.fx_history])
    try:
        if plugin_name == 'quarto-portfolio-report':
            protect_report_inputs(
                load_json(args.portfolio), portfolio_path=args.portfolio, snapshots_path=args.snapshots,
                output_dir=output_dir, options=report_options, dashboard_path=args.out,
                additional_inputs=(args.fx_history,) if args.include_current else (),
            )
        payload = run_output_pipeline(
            plugin_name=plugin_name,
            plugins_dir=plugins_dir,
            portfolio_path=args.portfolio,
            snapshots_path=snapshots_path,
            output_dir=output_dir,
            **({'options': report_options} if report_options else {}),
        )
    except (PluginEngineError, ValueError) as exc:
        if temp_dir is not None:
            temp_dir.cleanup()
        print(f"Visualize failed: {exc}", file=sys.stderr)
        return 1

    if temp_dir is not None:
        temp_dir.cleanup()

    dashboard_artifact = next(
        (a for a in payload.get("artifacts", []) if a.get("type") == "html_dashboard"),
        None,
    )
    generated_dashboard = (
        Path(dashboard_artifact["path"])
        if dashboard_artifact and isinstance(dashboard_artifact.get("path"), str)
        else Path(output_dir) / "dashboard.html"
    )

    target_dashboard = Path(args.out).resolve()
    target_dashboard.parent.mkdir(parents=True, exist_ok=True)
    if generated_dashboard.resolve() != target_dashboard:
        shutil.copy2(generated_dashboard, target_dashboard)

    print(f"Dashboard written to {target_dashboard}")
    deep_dive = Path(output_dir) / "portfolio-report.html"
    if deep_dive.exists():
        print(f"Deep-dive report written to {deep_dive}")
    return 0


def _counts_dict(counts: MergeCounts) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "inserted": counts.inserted,
        "updated": counts.updated,
        "skipped": counts.skipped,
    }
    if counts.collapsed:
        payload["collapsed"] = counts.collapsed
        payload["collapses"] = list(counts.collapses)
    return payload


def _sync_asset_type_catalog_from_plugins(
    portfolio: dict[str, Any], plugins_dir: str
) -> dict[str, int]:
    existing = portfolio.get("asset_type_catalog")
    if not isinstance(existing, list):
        existing = []
        portfolio["asset_type_catalog"] = existing

    existing_ids: set[str] = set()
    for item in existing:
        if isinstance(item, dict):
            item_id = str(item.get("id", "")).strip()
            if item_id:
                existing_ids.add(item_id)

    try:
        discovered, warnings = build_asset_type_catalog_with_warnings(plugins_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: asset type catalog sync failed: {exc}", file=sys.stderr)
        return {"added": 0, "total": len(existing_ids)}
    for warning in warnings:
        print(f"Warning: {warning}", file=sys.stderr)

    added = 0
    for item in discovered:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id", "")).strip()
        if not item_id or item_id in existing_ids:
            continue
        existing.append(item)
        existing_ids.add(item_id)
        added += 1

    return {"added": added, "total": len(existing_ids)}


def cmd_import_statement(args: argparse.Namespace) -> int:
    portfolio = copy.deepcopy(load_json(args.portfolio))
    check_financial_contract(portfolio)
    catalog_sync = _sync_asset_type_catalog_from_plugins(portfolio, args.plugins_dir)
    try:
        imported = run_import_pipeline(args.plugin, args.plugins_dir, args.input)
    except PluginEngineError as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1

    return _apply_statement(args, portfolio, imported, catalog_sync)


def _apply_statement(args: argparse.Namespace, portfolio: dict[str, Any], imported: dict[str, Any], catalog_sync: dict[str, Any]) -> int:
    previous_schema_version = portfolio.get("schema_version")
    import_run_id = args.import_run_id or f"run-{uuid.uuid4().hex[:16]}"
    ingested_at = args.ingested_at or _now_iso()
    source_system = imported.get("provider") or args.plugin

    diagnostics = import_diagnostics(imported)
    if isinstance(diagnostics, dict):
        diagnostics = copy.deepcopy(diagnostics)
        path = Path(args.input)
        if "document_fingerprint" not in diagnostics and path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(65536), b""):
                    digest.update(block)
            diagnostics["document_fingerprint"] = digest.hexdigest()
        imported.setdefault("metadata", {})["rikdom_import_diagnostics"] = diagnostics

    stamp_provenance(
        imported,
        source_system=source_system,
        import_run_id=import_run_id,
        ingested_at=ingested_at,
    )

    raw_imported = copy.deepcopy(imported)
    collapse_canonical = bool(getattr(args, "collapse_canonical", False))
    try:
        review_document = load_json(args.review_file) if getattr(args, "review_file", None) else None
        imported, review_report, review_state = prepare_reviewed_import(portfolio, imported, review_document, collapse_canonical=collapse_canonical)
    except (ValueError, TypeError, KeyError) as exc:
        print(f"Import failed: reviewed import preflight: {exc}", file=sys.stderr)
        return 1
    portfolio = reviewed_merge_base(portfolio, review_state)
    preflight_report = build_preflight_report(portfolio, imported)
    preflight_report["review"] = review_report
    for conflict in review_report["conflicts"]:
        preflight_report["issues"].append({"code": "REVIEW_SOURCE_CONFLICT", "severity": "error", "blocking": True, "row_key": f"{conflict['collection']}:{conflict['entity_id']}", "message": f"Changed source facts invalidate review {conflict['decision_id']}; explicit resolution required"})
        preflight_report["summary"]["issues_total"] += 1
        preflight_report["summary"]["blocking_issues"] += 1
        preflight_report["ok"] = False
    dry_run_diff = build_import_diff(
        portfolio, imported, collapse_canonical=collapse_canonical
    )
    dry_run = bool(getattr(args, "dry_run", False))
    write_requested = bool(args.write)
    write_applied = write_requested and not dry_run

    if not preflight_report.get("ok", False):
        print(
            json.dumps(
                {
                    "import_run_id": import_run_id,
                    "ingested_at": ingested_at,
                    "source_system": source_system,
                    "plugin": args.plugin,
                    "input": args.input,
                    "preflight": preflight_report,
                    "dry_run_diff": dry_run_diff,
                    "write": False,
                    "write_requested": write_requested,
                    "dry_run": dry_run,
                    "collapse_canonical": collapse_canonical,
                    "catalog_sync": catalog_sync,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        print(
            (
                "Import failed: preflight validation found "
                f"{preflight_report['summary']['blocking_issues']} blocking issue(s)"
            ),
            file=sys.stderr,
        )
        return 1

    try:
        merged, h_counts = merge_holdings(
            portfolio, imported, collapse_canonical=collapse_canonical
        )
        merged, a_counts = merge_activities(merged, imported)
        merged, lot_counts = merge_tax_lots(merged, imported)
        merged, observation_counts = merge_statement_observations(merged, imported)
        merge_import_diagnostics(merged, imported)
        if any(correction(a) for a in merged.get("activities", []) if isinstance(a, dict)):
            merged["schema_version"] = CORRECTION_SCHEMA_VERSION
        check_financial_contract(merged)
    except Exception as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1
    reconciliation: dict[str, Any] = {"status": "unavailable", "reason": "settings.base_currency is required for valuation"}
    reports = None
    if (merged.get("settings") or {}).get("base_currency"):
        fx_lock, fx_warnings = ensure_snapshot_fx_lock(merged, fx_history_path=getattr(args, "fx_history", None) or str(Path(args.portfolio).parent / "fx_rates.jsonl"), snapshot_timestamp=ingested_at, auto_ingest=False)
        result = aggregate_portfolio(merged, fx_rates_to_base=fx_lock["rates_to_base"])
        result.fx_lock = fx_lock
        result.warnings.extend(fx_warnings)
        reports = build_trust_reports(result, portfolio_id=_portfolio_id(merged), generated_at=ingested_at)
        reconciliation = {"status": "computed", "summary": reports["reconciliation"]["summary"], "coverage_summary": reports["reconciliation"]["coverage_summary"], "quantity_summary": reports["reconciliation"]["quantity_summary"], "total_value_base": result.total_value_base, "warnings": result.warnings, "invariant": reports["holding_trust"]["invariant"], "artifacts": []}
    retain_reviewed_import(merged, raw_imported, review_state)
    if write_applied:
        save_json(args.portfolio, merged)
        if getattr(args, "reconcile", False) and reports is not None:
            reconciliation["artifacts"] = write_trust_reports(reports, Path(getattr(args, "out_root", None) or "out") / "reports")

    log_entry = {
        "import_run_id": import_run_id,
        "ingested_at": ingested_at,
        "source_system": source_system,
        "plugin": args.plugin,
        "input": args.input,
        "preflight": preflight_report,
        "dry_run_diff": dry_run_diff,
        "holdings": _counts_dict(h_counts),
        "activities": _counts_dict(a_counts),
        "write": bool(write_applied),
        "write_requested": write_requested,
        "dry_run": dry_run,
        "collapse_canonical": collapse_canonical,
        "catalog_sync": catalog_sync,
        "import_diagnostics": diagnostics,
        "reconciliation": reconciliation,
    }
    if merged.get("schema_version") != previous_schema_version or any(correction(a) for a in imported.get("activities", [])):
        log_entry["contract_transition"] = {"from": previous_schema_version, "to": merged.get("schema_version"), "requires_correction_aware_reader": True}
    if "tax_lots" in imported:
        log_entry["tax_lots"] = _counts_dict(lot_counts)
    if "statement_observations" in imported:
        log_entry["statement_observations"] = _counts_dict(observation_counts)

    if args.import_log and write_applied:
        append_jsonl(args.import_log, log_entry)

    print(json.dumps(log_entry, indent=2, ensure_ascii=False))
    return 0


def cmd_activity_correct(args: argparse.Namespace) -> int:
    """Prepare a normal statement; the shared import boundary owns all writes."""
    portfolio = load_json(args.portfolio)
    check_financial_contract(portfolio)
    replacement = load_json(args.input)
    if not isinstance(replacement, dict) or not isinstance(replacement.get("id"), str) or not replacement["id"].strip():
        raise ValueError("Replacement must be a complete activity with its own stable id")
    previous = next((a for a in portfolio.get("activities", []) if a.get("id") == replacement["id"]), None)
    replacement.setdefault("created_at", previous.get("created_at") if previous else _now_iso())
    replacement.setdefault("idempotency_key", hashlib.sha256(f"manual-correction|{replacement['id']}".encode()).hexdigest()[:32])
    replacement["source_system"] = "manual"
    replacement.setdefault("extensions", {})["rikdom_correction"] = {"version": 1, "supersedes_activity_id": args.activity_id, "reason": args.reason}
    from jsonschema import Draft202012Validator, FormatChecker
    schema = json.loads(resource_files("rikdom._resources").joinpath("portfolio.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator({"$ref": "#/$defs/Activity", "$defs": schema["$defs"]}, format_checker=FormatChecker())
    errors = list(validator.iter_errors(replacement))
    if errors:
        raise ValueError(f"Invalid correction activity: {errors[0].message}")
    imported = {"provider": "manual", "activities": [replacement]}
    args.plugin = "manual-activity"
    catalog_sync = _sync_asset_type_catalog_from_plugins(portfolio, args.plugins_dir)
    return _apply_statement(args, portfolio, imported, catalog_sync)


def cmd_imports_list(args: argparse.Namespace) -> int:
    entries = load_jsonl(args.import_log)
    if args.source_system:
        entries = [e for e in entries if e.get("source_system") == args.source_system]
    if args.import_run_id:
        entries = [e for e in entries if e.get("import_run_id") == args.import_run_id]
    if args.limit < 0:
        print("--limit must be a non-negative integer", file=sys.stderr)
        return 2
    if args.limit:
        entries = entries[-args.limit :]
    print(json.dumps({"imports": entries}, indent=2, ensure_ascii=False))
    return 0


def cmd_plugins_list(args: argparse.Namespace) -> int:
    manifests = discover_plugins(args.plugins_dir)
    payload = []
    for m in manifests:
        payload.append(
            {
                "name": m.name,
                "version": m.version,
                "api_version": m.api_version,
                "plugin_types": m.plugin_types,
                "module": m.module,
                "class_name": m.class_name,
                "description": m.description,
                "path": str(m.path),
            }
        )
    print(json.dumps({"plugins": payload}, indent=2, ensure_ascii=False))
    return 0


_PLUGIN_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,63}$")


def _locate_sdk_template(plugin_type: str = 'source/input') -> Any:
    """Return the bundled ``template-plugin`` resource tree (a Traversable)."""
    root = resource_files("rikdom._resources").joinpath("template-enrichment" if plugin_type == "enrichment" else "template-plugin")
    if not root.is_dir():
        raise FileNotFoundError(
            "Bundled template-plugin resources are missing from rikdom._resources"
        )
    return root


def _render_template(text: str, substitutions: dict[str, str]) -> str:
    rendered = text
    for key, value in substitutions.items():
        rendered = rendered.replace("{{" + key + "}}", value)
    return rendered


def _render_manifest_template(text: str, substitutions: dict[str, str]) -> str:
    """Render ``plugin.json.template`` structurally.

    The manifest is parsed as JSON after a syntactic placeholder swap so that
    user-supplied values (name, description) are serialized with ``json.dumps``
    and cannot inject invalid JSON characters (quotes, backslashes, newlines).
    """
    sentinel_map: dict[str, str] = {}
    staged = text
    for key in substitutions:
        sentinel = f"__RIKDOM_TPL_{key.upper()}__"
        sentinel_map[sentinel] = substitutions[key]
        staged = staged.replace("{{" + key + "}}", sentinel)
    try:
        document = json.loads(staged)
    except json.JSONDecodeError as exc:
        raise ValueError(f"plugin.json template is not valid JSON: {exc}") from exc

    def _substitute(value: Any) -> Any:
        if isinstance(value, str):
            replaced = value
            for sentinel, actual in sentinel_map.items():
                replaced = replaced.replace(sentinel, actual)
            return replaced
        if isinstance(value, list):
            return [_substitute(item) for item in value]
        if isinstance(value, dict):
            return {k: _substitute(v) for k, v in value.items()}
        return value

    document = _substitute(document)
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def _copy_template_tree(
    source: Any, destination: Path, substitutions: dict[str, str]
) -> list[Path]:
    created: list[Path] = []
    with as_file(source) as source_path:
        source_root = Path(source_path)
        for src_path in sorted(source_root.rglob("*")):
            rel = src_path.relative_to(source_root)
            target_rel_name = rel.name
            if target_rel_name.endswith(".template"):
                target_rel_name = target_rel_name[: -len(".template")]
            target = destination / rel.parent / target_rel_name
            if src_path.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            raw = src_path.read_text(encoding="utf-8")
            if target.name == "plugin.json":
                rendered = _render_manifest_template(raw, substitutions)
            else:
                rendered = _render_template(raw, substitutions)
            target.write_text(rendered, encoding="utf-8")
            created.append(target)
    return created


def cmd_plugin_init(args: argparse.Namespace) -> int:
    name = args.name
    if not isinstance(name, str) or not _PLUGIN_NAME_PATTERN.fullmatch(name):
        print(
            (
                f"Invalid plugin name '{name}': must match "
                "^[a-z][a-z0-9-]{1,63}$ (lowercase letter start, 2-64 chars, "
                "lowercase letters/digits/hyphens only)"
            ),
            file=sys.stderr,
        )
        return 1
    if "/" in name or "\\" in name or ".." in name:
        print(
            f"Invalid plugin name '{name}': path separators are not allowed",
            file=sys.stderr,
        )
        return 1

    dest_root = Path(args.dest)
    plugin_dir = dest_root / name
    if plugin_dir.exists():
        print(
            f"Refusing to overwrite existing plugin directory: {plugin_dir}",
            file=sys.stderr,
        )
        return 1

    try:
        plugin_type = getattr(args, 'plugin_type', 'source/input')
        template_root = _locate_sdk_template(plugin_type) if plugin_type != 'source/input' else _locate_sdk_template()
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    description = args.description or "TODO: describe this plugin"
    substitutions = {
        "plugin_name": name,
        "plugin_description": description,
    }

    try:
        dest_root.mkdir(parents=True, exist_ok=True)
        plugin_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        print(
            f"Failed to create plugin directory {plugin_dir}: {exc}",
            file=sys.stderr,
        )
        return 1
    try:
        _copy_template_tree(template_root, plugin_dir, substitutions)
    except Exception as exc:
        shutil.rmtree(plugin_dir, ignore_errors=True)
        print(f"Failed to scaffold plugin: {exc}", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {"created": str(plugin_dir), "name": name},
            indent=2,
            ensure_ascii=False,
        )
    )
    print(
        (
            f"Scaffolded plugin '{name}' at {plugin_dir}. "
            f"Next: cd {plugin_dir} && uv run python -m unittest tests.test_plugin"
        ),
        file=sys.stderr,
    )
    return 0


def cmd_render_report(args: argparse.Namespace) -> int:
    try:
        payload = run_output_pipeline(
            plugin_name=args.plugin,
            plugins_dir=args.plugins_dir,
            portfolio_path=args.portfolio,
            snapshots_path=args.snapshots,
            output_dir=args.out_dir,
        )
    except PluginEngineError as exc:
        print(f"Render failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def cmd_storage_sync(args: argparse.Namespace) -> int:
    try:
        payload = run_storage_sync_pipeline(
            plugin_name=args.plugin,
            plugins_dir=args.plugins_dir,
            portfolio_path=args.portfolio,
            snapshots_path=args.snapshots,
            options={"db_path": args.db_path},
        )
    except PluginEngineError as exc:
        print(f"Storage sync failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def cmd_workspace_init(args: argparse.Namespace) -> int:
    names = (
        _parse_csv_names(args.portfolios)
        if args.portfolios
        else list(DEFAULT_WORKSPACE_PORTFOLIOS)
    )
    if not names:
        print("No portfolio names provided", file=sys.stderr)
        return 2
    try:
        for name in names:
            _validate_portfolio_name(name)
        _validate_portfolio_name(args.default_portfolio)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.default_portfolio not in names:
        print("--default-portfolio must be one of --portfolios", file=sys.stderr)
        return 2

    registry_path = Path(args.registry)
    if registry_path.exists() and not args.force:
        print(
            f"Registry already exists at {registry_path}. Pass --force to overwrite.",
            file=sys.stderr,
        )
        return 1

    entries = []
    for name in names:
        scoped = _portfolio_workspace_paths(name, args.data_dir, args.out_root)
        entries.append(
            {
                "name": name,
                "portfolio": scoped["portfolio"],
                "snapshots": scoped["snapshots"],
                "fx_history": scoped["fx_history"],
                "import_log": scoped["import_log"],
            }
        )

    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "default_portfolio": args.default_portfolio,
        "portfolios": entries,
    }
    save_json(registry_path, payload)

    seeded: list[str] = []
    if args.seed_sample:
        for entry in entries:
            seeded_portfolio = _copy_if_missing(
                entry["portfolio"], SAMPLE_PORTFOLIO_PATH
            )
            seeded_snapshots = _copy_if_missing(
                entry["snapshots"], SAMPLE_SNAPSHOTS_PATH
            )
            seeded_fx_history = _copy_if_missing(
                entry["fx_history"], SAMPLE_FX_HISTORY_PATH
            )
            if seeded_portfolio or seeded_snapshots or seeded_fx_history:
                seeded.append(entry["name"])

    print(
        json.dumps(
            {
                "status": "written",
                "registry": str(registry_path),
                "default_portfolio": args.default_portfolio,
                "portfolios": [e["name"] for e in entries],
                "seeded_from_sample": seeded,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_workspace_list(args: argparse.Namespace) -> int:
    payload = _load_portfolio_registry(args.registry)
    entries = _registry_entries(payload)
    listed = []
    for name in sorted(entries.keys()):
        entry = entries[name]
        portfolio = str(entry.get("portfolio", ""))
        snapshots = str(entry.get("snapshots", ""))
        import_log = str(entry.get("import_log", ""))
        fx_history = str(entry.get("fx_history", ""))
        listed.append(
            {
                "name": name,
                "portfolio": portfolio,
                "portfolio_exists": Path(portfolio).exists(),
                "snapshots": snapshots,
                "snapshots_exists": Path(snapshots).exists(),
                "fx_history": fx_history,
                "fx_history_exists": Path(fx_history).exists(),
                "import_log": import_log,
                "import_log_exists": Path(import_log).exists(),
            }
        )
    print(
        json.dumps(
            {
                "registry": args.registry,
                "default_portfolio": payload.get("default_portfolio"),
                "portfolios": listed,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def _merge_by_asset_class(
    target: dict[str, float], increment: dict[str, float]
) -> None:
    for asset_class, amount in increment.items():
        target[asset_class] = (target.get(asset_class, 0.0) + float(amount))


def cmd_workspace_rollup(args: argparse.Namespace) -> int:
    payload = _load_portfolio_registry(args.registry)
    entries = _registry_entries(payload)
    requested = (
        _parse_csv_names(args.portfolios) if args.portfolios else sorted(entries.keys())
    )
    if not requested:
        print("No portfolios available in registry", file=sys.stderr)
        return 1

    per_portfolio = []
    warnings: list[str] = []
    totals_by_currency: dict[str, dict[str, Any]] = {}

    for name in requested:
        entry = entries.get(name)
        if entry is None:
            warnings.append(f"Portfolio '{name}' not found in registry")
            continue
        portfolio_path = entry.get("portfolio")
        if not isinstance(portfolio_path, str) or not portfolio_path.strip():
            warnings.append(f"Portfolio '{name}' has invalid 'portfolio' path")
            continue
        try:
            portfolio = load_json(portfolio_path)
        except FileNotFoundError:
            warnings.append(f"Portfolio file not found for '{name}': {portfolio_path}")
            continue

        fx_history_path = entry.get("fx_history")
        if not isinstance(fx_history_path, str) or not fx_history_path.strip():
            fx_history_path = str(Path(portfolio_path).with_name("fx_rates.jsonl"))
        fx_lock, fx_warnings = ensure_snapshot_fx_lock(
            portfolio,
            fx_history_path=fx_history_path,
            snapshot_timestamp=_now_iso(),
            auto_ingest=False,
        )
        aggregate = aggregate_portfolio(
            portfolio,
            fx_rates_to_base=fx_lock.get("rates_to_base"),
        )
        aggregate.warnings.extend(fx_warnings)
        per_portfolio.append(
            {
                "name": name,
                "portfolio": portfolio_path,
                "base_currency": aggregate.base_currency,
                "portfolio_value_base": aggregate.total_value_base,
                "by_asset_class": aggregate.by_asset_class,
                "warnings": aggregate.warnings,
            }
        )

        currency_bucket = totals_by_currency.setdefault(
            aggregate.base_currency,
            {"portfolio_value_base": 0.0, "by_asset_class": {}},
        )
        currency_bucket["portfolio_value_base"] = (currency_bucket["portfolio_value_base"] + aggregate.total_value_base)
        _merge_by_asset_class(
            currency_bucket["by_asset_class"], aggregate.by_asset_class
        )

    if not per_portfolio:
        print(
            json.dumps(
                {"status": "empty", "warnings": warnings}, indent=2, ensure_ascii=False
            )
        )
        return 1

    response: dict[str, Any] = {
        "registry": args.registry,
        "portfolios": per_portfolio,
        "warnings": warnings,
    }

    if len(totals_by_currency) == 1:
        base_currency = next(iter(totals_by_currency.keys()))
        response["base_currency"] = base_currency
        response["totals"] = totals_by_currency[base_currency]
    else:
        response["totals_by_currency"] = totals_by_currency
        response["warning"] = (
            "Multiple base currencies found; totals are grouped by currency."
        )

    print(json.dumps(response, indent=2, ensure_ascii=False))
    return 0


def _backup_path(portfolio_path: Path) -> Path:
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return portfolio_path.with_name(f"{portfolio_path.name}.bak-{stamp}")


_SCHEMA_MISSING_KEYS = {"schema_version", "schema_uri"}


def _is_schema_only_precheck_error(err: str) -> bool:
    if err.startswith("Missing top-level keys: "):
        raw_keys = err.split(":", maxsplit=1)[1]
        missing_keys = {part.strip() for part in raw_keys.split(",") if part.strip()}
        return bool(missing_keys) and missing_keys.issubset(_SCHEMA_MISSING_KEYS)

    schema_prefixes = (
        "'schema_version'",
        "'schema_uri'",
        "schema_version ",
        "schema_uri ",
    )
    return err.startswith(schema_prefixes)


def _is_same_path(left: Path, right: Path) -> bool:
    return left.resolve(strict=False) == right.resolve(strict=False)


def _optional_export_path(
    value: str | None,
    *,
    explicit: bool,
    label: str,
) -> str | None:
    if not value:
        return None
    if Path(value).exists():
        return value
    if explicit:
        raise ExportBundleError(f"Requested export input not found: {label}={value}")
    return None


def cmd_export(args: argparse.Namespace) -> int:
    try:
        manifest = create_export_bundle(
            args.output,
            created_at=_now_iso(),
            portfolio=args.portfolio,
            snapshots=_optional_export_path(
                args.snapshots,
                explicit=getattr(args, "_snapshots_explicit", False),
                label="snapshots",
            ),
            fx_history=_optional_export_path(
                args.fx_history,
                explicit=getattr(args, "_fx_history_explicit", False),
                label="fx_history",
            ),
            policy=_optional_export_path(
                args.policy,
                explicit=getattr(args, "_policy_explicit", False),
                label="policy",
            ),
        )
    except ExportBundleError as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {"status": "written", "output": args.output, **manifest},
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def cmd_verify_export(args: argparse.Namespace) -> int:
    try:
        manifest = verify_export_bundle(args.bundle)
    except (FileNotFoundError, ExportBundleError, zipfile.BadZipFile) as exc:
        print(f"Bundle verification failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"status": "verified", **manifest}, indent=2, ensure_ascii=False))
    return 0


def cmd_replay_export(args: argparse.Namespace) -> int:
    try:
        response = replay_export_bundle(args.bundle, args.restore_dir)
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        print(f"Analysis replay failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(response, indent=2, ensure_ascii=False))
    return 0


def _write_import_payload(
    path: str | Path,
    data: bytes,
    *,
    no_backup: bool,
) -> str | None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    backup_written: str | None = None
    if target.exists() and not no_backup:
        backup = _backup_path(target)
        shutil.copy2(target, backup)
        backup_written = str(backup)
    target.write_bytes(data)
    return backup_written


def cmd_import_export(args: argparse.Namespace) -> int:
    try:
        manifest, payloads = read_verified_payloads(args.bundle)
    except (FileNotFoundError, ExportBundleError, zipfile.BadZipFile) as exc:
        print(f"Bundle verification failed: {exc}", file=sys.stderr)
        return 1

    if "analysis_run" in payloads:
        print("Use replay-export --restore-dir to restore a captured analysis", file=sys.stderr)
        return 1

    portfolio_bytes = payloads.get("portfolio")
    if portfolio_bytes is None:
        print("Bundle missing portfolio payload; use restore-analysis for captured analysis bundles", file=sys.stderr)
        return 1
    try:
        portfolio = json.loads(portfolio_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"Invalid portfolio payload: {exc}", file=sys.stderr)
        return 1
    portfolio_errors = validate_portfolio(portfolio)
    if portfolio_errors:
        print("Refusing to import an invalid portfolio:", file=sys.stderr)
        for err in portfolio_errors:
            print(f"- {err}", file=sys.stderr)
        return 1

    policy_bytes = payloads.get("policy")
    if policy_bytes is not None:
        try:
            policy_payload = json.loads(policy_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"Invalid policy payload: {exc}", file=sys.stderr)
            return 1
        policy_errors = validate_policy(policy_payload)
        cross_errors, cross_warnings = cross_validate_account_ids(
            portfolio, policy_payload
        )
        policy_errors.extend(cross_errors)
        if policy_errors:
            print("Refusing to import an invalid policy:", file=sys.stderr)
            for err in policy_errors:
                print(f"- {err}", file=sys.stderr)
            for warn in cross_warnings:
                print(f"- (warn) {warn}", file=sys.stderr)
            return 1

    written: dict[str, str] = {}
    backups: dict[str, str] = {}
    targets = {
        "portfolio": args.portfolio,
        "snapshots": args.snapshots,
        "fx_history": args.fx_history,
        "policy": args.policy,
    }
    available = [kind for kind in targets if kind in payloads and targets[kind]]

    if args.dry_run:
        print(
            json.dumps(
                {
                    "status": "verified",
                    "dry_run": True,
                    "would_write": {kind: targets[kind] for kind in available},
                    "manifest": manifest,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    for kind in available:
        backup = _write_import_payload(
            targets[kind], payloads[kind], no_backup=args.no_backup
        )
        written[kind] = targets[kind]
        if backup:
            backups[kind] = backup

    response: dict[str, Any] = {"status": "imported", "written": written}
    if backups:
        response["backups"] = backups
    print(json.dumps(response, indent=2, ensure_ascii=False))
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    portfolio_path = Path(args.portfolio)
    try:
        portfolio = load_json(portfolio_path)
    except FileNotFoundError:
        print(f"Portfolio not found: {portfolio_path}", file=sys.stderr)
        return 1

    pre_errors = [
        err
        for err in validate_portfolio(portfolio)
        if not _is_schema_only_precheck_error(err)
    ]
    if pre_errors:
        print("Refusing to migrate an invalid portfolio:", file=sys.stderr)
        for err in pre_errors:
            print(f"- {err}", file=sys.stderr)
        return 1

    raw_version = portfolio.get("schema_version")
    if not isinstance(raw_version, str):
        print("Portfolio missing string 'schema_version'", file=sys.stderr)
        return 1

    try:
        current = parse_version(raw_version)
    except ValueError as exc:
        print(f"Invalid schema_version: {exc}", file=sys.stderr)
        return 1

    target_str = args.to or format_version(CURRENT_SCHEMA_VERSION)
    try:
        target = parse_version(target_str)
    except ValueError as exc:
        print(f"Invalid --to: {exc}", file=sys.stderr)
        return 1

    try:
        steps = plan_migrations(current, target)
    except MigrationPlanError as exc:
        print(f"Migration planning failed: {exc}", file=sys.stderr)
        return 1

    if not steps:
        print(
            json.dumps(
                {
                    "from": format_version(current),
                    "to": format_version(target),
                    "status": "noop",
                },
                indent=2,
            )
        )
        return 0

    migrated, applied = apply_migrations(portfolio, steps)

    post_errors = validate_portfolio(migrated)
    if post_errors:
        print("Migration produced an invalid portfolio:", file=sys.stderr)
        for err in post_errors:
            print(f"- {err}", file=sys.stderr)
        return 1

    payload: dict = {
        "from": format_version(current),
        "to": format_version(target),
        "steps": [
            {
                "from": format_version(step.from_version),
                "to": format_version(step.to_version),
                "description": step.description,
                "changes": step.changes,
            }
            for step in applied
        ],
        "dry_run": bool(args.dry_run),
    }

    if args.dry_run:
        payload["status"] = "planned"
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    output_path = Path(args.output) if args.output else portfolio_path
    in_place = _is_same_path(output_path, portfolio_path)
    backup_written: str | None = None
    if in_place and not args.no_backup:
        backup = _backup_path(portfolio_path)
        shutil.copy2(portfolio_path, backup)
        backup_written = str(backup)

    save_json(output_path, migrated)

    payload["status"] = "written"
    payload["output"] = str(output_path)
    if backup_written:
        payload["backup"] = backup_written
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def cmd_migrate_policy(args: argparse.Namespace) -> int:
    policy_path = Path(args.policy)
    try:
        policy = load_json(policy_path)
    except FileNotFoundError:
        print(f"Policy not found: {policy_path}", file=sys.stderr)
        return 1

    raw_version = policy.get("schema_version")
    if not isinstance(raw_version, str):
        print("Policy missing string 'schema_version'", file=sys.stderr)
        return 1

    try:
        current = parse_version(raw_version)
    except ValueError as exc:
        print(f"Invalid schema_version: {exc}", file=sys.stderr)
        return 1

    target_str = args.to or format_version(CURRENT_POLICY_SCHEMA_VERSION)
    try:
        target = parse_version(target_str)
    except ValueError as exc:
        print(f"Invalid --to: {exc}", file=sys.stderr)
        return 1

    try:
        steps = plan_policy_migrations(current, target)
    except PolicyMigrationPlanError as exc:
        print(f"Policy migration planning failed: {exc}", file=sys.stderr)
        return 1

    if not steps:
        print(
            json.dumps(
                {
                    "from": format_version(current),
                    "to": format_version(target),
                    "status": "noop",
                },
                indent=2,
            )
        )
        return 0

    migrated, applied = apply_policy_migrations(policy, steps)

    post_errors = validate_policy(migrated)
    if post_errors:
        print("Policy migration produced an invalid policy:", file=sys.stderr)
        for err in post_errors:
            print(f"- {err}", file=sys.stderr)
        return 1

    payload: dict = {
        "from": format_version(current),
        "to": format_version(target),
        "steps": [
            {
                "from": format_version(step.from_version),
                "to": format_version(step.to_version),
                "description": step.description,
                "changes": step.changes,
            }
            for step in applied
        ],
        "dry_run": bool(args.dry_run),
    }

    if args.dry_run:
        payload["status"] = "planned"
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    output_path = Path(args.output) if args.output else policy_path
    in_place = _is_same_path(output_path, policy_path)
    backup_written: str | None = None
    if in_place and not args.no_backup:
        backup = _backup_path(policy_path)
        shutil.copy2(policy_path, backup)
        backup_written = str(backup)

    save_json(output_path, migrated)

    payload["status"] = "written"
    payload["output"] = str(output_path)
    if backup_written:
        payload["backup"] = backup_written
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def _run_backfill(
    args: argparse.Namespace,
    operation,
    label: str,
    *,
    operation_kwargs: dict | None = None,
) -> int:
    portfolio_path = Path(args.portfolio)
    try:
        portfolio = load_json(portfolio_path)
    except FileNotFoundError:
        print(f"Portfolio not found: {portfolio_path}", file=sys.stderr)
        return 1

    pre_errors = validate_portfolio(portfolio)
    if pre_errors:
        print(
            f"Refusing to backfill {label}: portfolio failed validation",
            file=sys.stderr,
        )
        for err in pre_errors:
            print(f"- {err}", file=sys.stderr)
        return 1

    new_portfolio, report = operation(portfolio, **(operation_kwargs or {}))

    post_errors = validate_portfolio(new_portfolio)
    if post_errors:
        print(f"Backfill {label} produced an invalid portfolio:", file=sys.stderr)
        for err in post_errors:
            print(f"- {err}", file=sys.stderr)
        return 1

    payload: dict[str, Any] = {
        "operation": label,
        "from": str(portfolio_path),
        "touched": report.touched,
        "skipped": report.skipped,
        "warnings": report.warnings,
        "counts": {
            "touched": len(report.touched),
            "skipped": len(report.skipped),
            "warnings": len(report.warnings),
        },
        "dry_run": bool(args.dry_run),
    }

    if args.dry_run or not report.touched:
        payload["status"] = "planned" if args.dry_run else "noop"
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    output_path = Path(args.output) if args.output else portfolio_path
    in_place = _is_same_path(output_path, portfolio_path)
    backup_written: str | None = None
    if in_place and not args.no_backup:
        backup = _backup_path(portfolio_path)
        shutil.copy2(portfolio_path, backup)
        backup_written = str(backup)

    save_json(output_path, new_portfolio)

    payload["status"] = "written"
    payload["output"] = str(output_path)
    if backup_written:
        payload["backup"] = backup_written
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def cmd_backfill_exposure(args: argparse.Namespace) -> int:
    return _run_backfill(
        args,
        backfill_exposure,
        "exposure",
        operation_kwargs={"include_catalog": bool(args.include_catalog)},
    )


def cmd_backfill_cashflows(args: argparse.Namespace) -> int:
    return _run_backfill(
        args,
        backfill_cashflows,
        "cashflows",
        operation_kwargs={"force": bool(args.force)},
    )


def cmd_compact(args: argparse.Namespace) -> int:
    policy = CompactionPolicy(
        daily_days=args.daily_days,
        weekly_days=args.weekly_days,
    )
    journal_path = Path(args.snapshots)
    verify = verify_journal(journal_path)
    payload: dict = {
        "path": str(journal_path),
        "verify": {
            "ok_rows": verify.ok_rows,
            "torn_tail_bytes": verify.torn_tail_bytes,
            "total_bytes": verify.total_bytes,
        },
    }

    rotate_bytes = args.rotate_bytes if args.rotate_bytes is not None else 0

    if args.dry_run:
        from .storage import load_jsonl as _load_jsonl
        from .journal import select_compacted

        rows = _load_jsonl(journal_path)
        kept = select_compacted(rows, policy=policy)
        payload["status"] = "planned"
        payload["policy"] = {
            "daily_days": policy.daily_days,
            "weekly_days": policy.weekly_days,
        }
        if args.rotate:
            current_bytes = journal_path.stat().st_size if journal_path.exists() else 0
            payload["rotation"] = {
                "requested": True,
                "threshold_bytes": rotate_bytes,
                "current_bytes": current_bytes,
                "would_rotate": bool(
                    journal_path.exists() and current_bytes >= rotate_bytes
                ),
            }
        payload["rows_before"] = len(rows)
        payload["rows_after"] = len(kept)
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    archived: Path | None = None
    if args.rotate:
        archived = rotate_journal(journal_path, max_bytes=rotate_bytes)
        if archived is not None:
            payload["rotated_to"] = str(archived)

    before, after = compact_snapshots(
        journal_path,
        policy=policy,
        keep_backup=not args.no_backup,
    )
    payload["status"] = "written"
    payload["rows_before"] = before
    payload["rows_after"] = after
    if not args.no_backup:
        payload["backup"] = str(journal_path.with_name(journal_path.name + ".bak"))
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def _add_workspace_options(
    parser: argparse.ArgumentParser,
    *,
    with_out_root: bool = False,
    with_portfolio_name: bool = False,
    with_registry: bool = False,
) -> None:
    parser.add_argument(
        "--data-dir",
        default=None,
        help=f"Workspace data root (default: {DEFAULT_DATA_DIR})",
    )
    if with_out_root:
        parser.add_argument(
            "--out-root",
            default=None,
            help=f"Workspace output root (default: {DEFAULT_OUT_ROOT})",
        )
    if with_registry:
        parser.add_argument(
            "--registry",
            default=None,
            help=f"Portfolio registry path (default: <data-dir>/{Path(DEFAULT_REGISTRY_PATH).name})",
        )
    if with_portfolio_name:
        parser.add_argument(
            "--portfolio-name",
            default=None,
            help="Use paths from registry entry for this portfolio name",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rikdom")
    sub = parser.add_subparsers(dest="command", required=True)

    p_enrichment = sub.add_parser('enrichment', help='Replay normalized local market data through an explicitly selected provider')
    p_enrichment.add_argument('--plugin', required=True)
    p_enrichment.add_argument('--plugins-dir', default='plugins')
    p_enrichment.add_argument('--request', required=True, help='Strict version 1.0 local JSON request; no canonical writes')
    p_enrichment.set_defaults(func=cmd_enrichment)

    p_market = sub.add_parser("market-series", help="Replay a local price or FX series without changing files")
    p_market.add_argument("--input", required=True, help="Versioned local market series JSON file")
    p_market.add_argument("--series", required=True, help="Exact series identity in the input file")
    p_market.add_argument("--as-of", required=True, help="Historical UTC timestamp, inclusive")
    p_market.add_argument("--max-age-seconds", required=True, type=float, help="Maximum effective observation age, inclusive")
    p_market.add_argument("--retrieved-before", help="Inclusive UTC retrieval cutoff; omitted uses all file vintages")
    p_market.set_defaults(func=cmd_market_series)

    p_connector = sub.add_parser("connector", help="Query an explicitly selected external connector plugin")
    connector_sub = p_connector.add_subparsers(dest="connector_command", required=True)
    for name, description in (
        ("describe", "Describe connector operations without a network request"),
        ("query", "Query an external connector and print JSON with acquisition provenance"),
    ):
        command = connector_sub.add_parser(name, help=description)
        command.add_argument("--plugin", required=True)
        command.add_argument("--plugins-dir", default="plugins")
        if name == "query":
            command.add_argument("--operation", required=True)
            command.add_argument("--params", default="{}", help="Connector parameters as a JSON object")
        command.set_defaults(func=cmd_connector)

    p_validate = sub.add_parser("validate", help="Validate portfolio structure")
    p_validate.add_argument("--portfolio", default=None)
    p_validate.add_argument(
        "--policy",
        default=None,
        help="Path to policy.json; enables cross-file account_id checking",
    )
    _add_workspace_options(
        p_validate, with_out_root=True, with_portfolio_name=True, with_registry=True
    )
    p_validate.set_defaults(func=cmd_validate)

    p_aggregate = sub.add_parser("aggregate", help="Aggregate holdings by asset class")
    p_aggregate.add_argument("--portfolio", default=None)
    p_aggregate.add_argument("--fx-history", default=None)
    p_aggregate.add_argument("--bundle", default=None, help="Capture this calculation as a reproducible analysis ZIP")
    p_aggregate.add_argument(
        "--include-trust",
        action="store_true",
        help="Add per-holding trust, findings and selected FX context to stdout (not the bundle result)",
    )
    p_aggregate.add_argument(
        "--strict-quality",
        action="store_true",
        help="Treat missing FX conversion warnings as hard errors",
    )
    _add_workspace_options(
        p_aggregate, with_out_root=True, with_portfolio_name=True, with_registry=True
    )
    p_aggregate.set_defaults(func=cmd_aggregate)

    p_reconcile = sub.add_parser(
        "reconcile",
        help="Generate calculation-trust + reconciliation reports",
    )
    p_reconcile.add_argument("--portfolio", default=None)
    p_reconcile.add_argument("--fx-history", default=None)
    p_reconcile.add_argument(
        "--strict-quality",
        action="store_true",
        help="Treat missing FX conversion warnings as hard errors",
    )
    p_reconcile.add_argument(
        "--format",
        choices=("both", "json", "md"),
        default="both",
        help="Which report formats to write (default: both)",
    )
    p_reconcile.add_argument(
        "--out-dir",
        default=None,
        help="Directory to write report files into (default: <out-root>/reports, "
        "or <out-root>/reports/<portfolio-name> when --portfolio-name is set)",
    )
    _add_workspace_options(
        p_reconcile, with_out_root=True, with_portfolio_name=True, with_registry=True
    )
    p_reconcile.set_defaults(func=cmd_reconcile)

    p_income = sub.add_parser("income", help="Summarize received dividend and interest in native currencies")
    p_income.add_argument("--portfolio", default=None)
    p_income.add_argument("--start", help="Inclusive start date (YYYY-MM-DD)")
    p_income.add_argument("--end", help="Inclusive end date (YYYY-MM-DD)")
    p_income.add_argument("--income-plan", help="Local versioned announcements, payment links, and declared cost bases")
    p_income.add_argument("--out-dir", default=None, help="Report directory (default: <out-root>/reports[/<portfolio-name>])")
    p_income.add_argument("--format", choices=("json", "markdown", "both"), default="both")
    _add_workspace_options(p_income, with_out_root=True, with_portfolio_name=True, with_registry=True)
    p_income.set_defaults(func=cmd_income)

    p_snapshot = sub.add_parser(
        "snapshot", help="Append one snapshot into JSONL history"
    )
    p_snapshot.add_argument("--portfolio", default=None)
    p_snapshot.add_argument("--snapshots", default=None)
    p_snapshot.add_argument("--fx-history", default=None)
    p_snapshot.add_argument("--timestamp")
    p_snapshot.add_argument("--fx-provider", default=None, help="Explicit connector plugin used to acquire missing FX")
    p_snapshot.add_argument("--plugins-dir", default="plugins")
    p_snapshot.add_argument(
        "--no-fx-auto-ingest",
        action="store_true",
        help="Disable automatic fetch of missing FX rates during snapshot",
    )
    p_snapshot.add_argument(
        "--strict-quality",
        action="store_true",
        help="Treat missing FX conversion warnings as hard errors",
    )
    p_snapshot.add_argument(
        "--rotate-bytes",
        type=int,
        default=0,
        help="Rotate --snapshots before appending if it exceeds this size (0 disables)",
    )
    p_snapshot.add_argument(
        "--policy",
        default=None,
        help="Path to policy.json; when supplied, totals.by_strategic_bucket "
        "is stamped onto the snapshot using the policy's strategic_allocation targets",
    )
    _add_workspace_options(
        p_snapshot, with_out_root=True, with_portfolio_name=True, with_registry=True
    )
    p_snapshot.set_defaults(func=cmd_snapshot)

    p_performance = sub.add_parser(
        "performance",
        help="Compute portfolio linked TWR or disclosed Dietz fallback and annualized XIRR",
    )
    p_performance.add_argument("--portfolio", default=None)
    p_performance.add_argument("--snapshots", default=None)
    p_performance.add_argument("--fx-history", default=None)
    p_performance.add_argument(
        "--historical-fx", default=None, metavar="CONFIG",
        help="Read local version 1.0 dated FX configuration for cashflows and benchmark comparisons; no undated fallback",
    )
    p_performance.add_argument('--historical-valuations', metavar='CONFIG', help='Replay explicit historical positions using local price/FX series; never fall back on missing inputs')
    p_performance.add_argument('--profit-basis', metavar='JSON', help='Reviewed period history, FIFO opening lots and bookend position evidence')
    p_performance.add_argument(
        "--flow-valuations", default=None,
        help="Read-only version 1 JSON with explicit base-currency before/after external flow valuations (portfolio scope only)",
    )
    p_performance.add_argument(
        "--since",
        default=None,
        help="Window start as ISO date or datetime (default: earliest snapshot)",
    )
    p_performance.add_argument(
        "--until",
        default=None,
        help="Window end as ISO date or datetime (default: most recent snapshot)",
    )
    p_performance.add_argument(
        "--policy",
        default=None,
        help="Path to policy.json; enables benchmark TWR resolution",
    )
    p_performance.add_argument(
        "--benchmarks-dir",
        default="data/benchmarks",
        help="Directory containing <benchmark_id>.jsonl level series",
    )
    p_performance.add_argument(
        "--by",
        choices=("portfolio", "account", "strategic_bucket", "instrument"),
        default="portfolio",
        help="Slice the output: 'account' adds per-account TWR/MWR (requires "
        "snapshots with totals.by_account); 'strategic_bucket' adds per-bucket "
        "TWR/MWR (requires --policy and snapshots with totals.by_strategic_bucket); "
        "'instrument' measures return since acquisition from dated activities",
    )
    p_performance.add_argument(
        "--instrument", default=None,
        help="Ticker or holding id to select with --by instrument (default: all invested holdings)",
    )
    p_performance.add_argument(
        "--terminal-value", type=float, default=None,
        help="Explicit terminal proceeds in the instrument currency; requires --instrument and --until",
    )
    _add_workspace_options(
        p_performance, with_out_root=True, with_portfolio_name=True, with_registry=True
    )
    p_performance.set_defaults(func=cmd_performance)

    from .analysis_runs import cmd_analysis
    p_capture = sub.add_parser(
        "capture-analysis", parents=[p_performance], add_help=False,
        help="Capture exact local performance inputs and result for offline replay",
    )
    p_capture.add_argument("--output", required=True, help="New immutable run directory")
    p_capture.set_defaults(func=cmd_analysis)
    for name in ("replay-analysis", "export-analysis", "restore-analysis"):
        command = sub.add_parser(name)
        command.add_argument("--bundle" if name == "restore-analysis" else "--run", required=True)
        if name != "replay-analysis":
            command.add_argument("--output", required=True)
        if name == "export-analysis":
            command.add_argument("--redacted", action="store_true", help="Omit private evidence and results; cannot replay")
            command.add_argument("--dry-run", action="store_true", help="Preview exact inventory without writing")
            command.add_argument("--omit-input", action="append", default=[], metavar="ROLE", help="Omit a required input role; export becomes non-replayable")
            command.add_argument("--omission-reason", choices=("user", "license"), default="user")
        command.set_defaults(func=cmd_analysis)

    from .analysis_comparison import cmd_compare_analysis
    p_compare = sub.add_parser('compare-analysis', help='Compare recorded performance evidence without replay or writes')
    p_compare.add_argument('--before', required=True, help='Complete saved performance run directory')
    p_compare.add_argument('--after', required=True, help='Complete saved performance run directory')
    p_compare.set_defaults(func=cmd_compare_analysis)

    p_funded_ratio = sub.add_parser(
        "funded-ratio",
        help="Compute deterministic funded-ratio projections for policy objectives",
    )
    p_funded_ratio.add_argument("--portfolio", default=None)
    p_funded_ratio.add_argument("--policy", required=True)
    p_funded_ratio.add_argument("--fx-history", default=None)
    p_funded_ratio.add_argument(
        "--as-of",
        default=None,
        help="Projection start date as YYYY-MM-DD (default: today)",
    )
    p_funded_ratio.add_argument(
        "--strict-quality",
        action="store_true",
        help="Treat missing FX conversion warnings as hard errors",
    )
    _add_workspace_options(
        p_funded_ratio,
        with_out_root=True,
        with_portfolio_name=True,
        with_registry=True,
    )
    p_funded_ratio.set_defaults(func=cmd_funded_ratio)

    p_compact = sub.add_parser(
        "compact", help="Compact and/or rotate a snapshots journal"
    )
    p_compact.add_argument("--snapshots", default=None)
    p_compact.add_argument("--daily-days", type=int, default=DEFAULT_POLICY.daily_days)
    p_compact.add_argument(
        "--weekly-days", type=int, default=DEFAULT_POLICY.weekly_days
    )
    p_compact.add_argument("--dry-run", action="store_true")
    p_compact.add_argument("--no-backup", action="store_true")
    p_compact.add_argument(
        "--rotate",
        action="store_true",
        help="Rotate the journal aside before compacting",
    )
    p_compact.add_argument(
        "--rotate-bytes",
        type=int,
        default=None,
        help=f"Rotate only if above this size (default: always with --rotate; {DEFAULT_ROTATE_BYTES} threshold when set)",
    )
    _add_workspace_options(p_compact)
    p_compact.set_defaults(func=cmd_compact)

    p_viz = sub.add_parser(
        "viz",
        help="Generate plugin-driven quickview + deep-dive HTML reports",
    )
    p_viz.add_argument("--portfolio", default=None)
    p_viz.add_argument("--snapshots", default=None)
    p_viz.add_argument("--fx-history", default=None, action=_StoreExplicitAction)
    p_viz.add_argument("--out", default=None)
    p_viz.add_argument("--include-current", action="store_true")
    for option in ('historical-fx', 'flow-valuations', 'historical-valuations', 'profit-basis', 'policy', 'since', 'until'):
        p_viz.add_argument('--' + option, default=None)
    p_viz.add_argument('--benchmarks-dir', default='data/benchmarks', action=_StoreExplicitAction)
    p_viz.add_argument("--plugin", default="quarto-portfolio-report")
    p_viz.add_argument("--plugins-dir", default="plugins")
    _add_workspace_options(
        p_viz, with_out_root=True, with_portfolio_name=True, with_registry=True
    )
    p_viz.set_defaults(func=cmd_viz)

    def _deprecated_viz_alias(alias: str):
        def _run(args: argparse.Namespace) -> int:
            print(
                f"[deprecation] `rikdom {alias}` is deprecated; use `rikdom viz` instead.",
                file=sys.stderr,
            )
            out_dir = getattr(args, "out_dir", None)
            if (
                out_dir
                and getattr(args, "_out_dir_explicit", False)
                and not getattr(args, "_out_explicit", False)
            ):
                args.out = str(Path(out_dir) / "dashboard.html")
            return cmd_viz(args)

        return _run

    def _register_viz_alias(name: str, help_text: str) -> None:
        parser_alias = sub.add_parser(name, help=help_text)
        parser_alias.add_argument("--portfolio", default=None)
        parser_alias.add_argument("--snapshots", default=None)
        parser_alias.add_argument("--fx-history", default=None)
        parser_alias.add_argument("--out", default=None, action=_StoreExplicitAction)
        parser_alias.add_argument("--include-current", action="store_true")
        # render-report historical flags (accepted for compatibility)
        parser_alias.add_argument("--plugin", default=None)
        parser_alias.add_argument("--plugins-dir", default=None)
        parser_alias.add_argument(
            "--out-dir", default=None, action=_StoreExplicitAction
        )
        _add_workspace_options(
            parser_alias,
            with_out_root=True,
            with_portfolio_name=True,
            with_registry=True,
        )
        parser_alias.set_defaults(
            func=_deprecated_viz_alias(name),
            _out_explicit=False,
            _out_dir_explicit=False,
        )

    _register_viz_alias("visualize", "Deprecated alias for `viz`")
    _register_viz_alias("render-report", "Deprecated alias for `viz`")

    p_import = sub.add_parser(
        "import-statement", help="Import holdings using a community plugin"
    )
    p_import.add_argument("--portfolio", default=None)
    p_import.add_argument("--plugin", required=True)
    p_import.add_argument("--input", required=True)
    p_import.add_argument("--plugins-dir", default="plugins")
    p_import.add_argument("--write", action="store_true")
    p_import.add_argument("--review-file", default=None, help="Version 1 reviewed mappings or revision-bound conflict resolutions (preview before --write)")
    p_import.add_argument("--reconcile", action="store_true", help="Write trust/reconciliation artifacts after applying an import")
    p_import.add_argument("--fx-history", default=None)
    p_import.add_argument(
        "--dry-run",
        action="store_true",
        help="Run preflight + merge diff without writing portfolio/import log",
    )
    p_import.add_argument("--import-log", default=None)
    p_import.add_argument(
        "--collapse-canonical",
        action="store_true",
        help=(
            "When an incoming holding's id is new but its metadata.canonical_key "
            "matches an existing holding, collapse the two into one slot "
            "(preserves the existing id). Off by default."
        ),
    )
    p_import.add_argument(
        "--import-run-id",
        default=None,
        help="Override generated run id (mainly for tests).",
    )
    p_import.add_argument(
        "--ingested-at", default=None, help="Override ingested_at timestamp (ISO-8601)."
    )
    _add_workspace_options(
        p_import, with_out_root=True, with_portfolio_name=True, with_registry=True
    )
    p_import.set_defaults(func=cmd_import_statement)

    p_activity = sub.add_parser("activity", help="Auditable manual activity corrections")
    activity_sub = p_activity.add_subparsers(dest="activity_command", required=True)
    p_correct = activity_sub.add_parser("correct", help="Preview or append a replacement, preserving the original")
    p_correct.add_argument("activity_id")
    p_correct.add_argument("--input", required=True)
    p_correct.add_argument("--reason", required=True)
    p_correct.add_argument("--portfolio", default=None)
    p_correct.add_argument("--plugins-dir", default="plugins")
    p_correct.add_argument("--write", action="store_true")
    p_correct.add_argument("--dry-run", action="store_true")
    p_correct.add_argument("--reconcile", action="store_true")
    p_correct.add_argument("--fx-history", default=None)
    p_correct.add_argument("--import-log", default=None)
    p_correct.add_argument("--import-run-id", default=None)
    p_correct.add_argument("--ingested-at", default=None)
    p_correct.set_defaults(collapse_canonical=False, func=cmd_activity_correct)
    _add_workspace_options(p_correct, with_out_root=True, with_portfolio_name=True, with_registry=True)

    p_imports = sub.add_parser("imports", help="Inspect import run history")
    _add_workspace_options(p_imports)
    p_imports_sub = p_imports.add_subparsers(dest="imports_command", required=True)
    p_imports_list = p_imports_sub.add_parser(
        "list", help="List import run log entries"
    )
    p_imports_list.add_argument("--import-log", default=None)
    p_imports_list.add_argument("--source-system", default=None)
    p_imports_list.add_argument("--import-run-id", default=None)
    p_imports_list.add_argument("--limit", type=int, default=0)
    _add_workspace_options(p_imports_list, with_portfolio_name=True, with_registry=True)
    p_imports_list.set_defaults(func=cmd_imports_list)

    p_plugins = sub.add_parser("plugins", help="Inspect plugins")
    p_plugins_sub = p_plugins.add_subparsers(dest="plugins_command", required=True)
    p_plugins_list = p_plugins_sub.add_parser("list", help="List plugin manifests")
    p_plugins_list.add_argument("--plugins-dir", default="plugins")
    p_plugins_list.set_defaults(func=cmd_plugins_list)

    p_plugin = sub.add_parser("plugin", help="Author plugins (scaffold new ones)")
    p_plugin_sub = p_plugin.add_subparsers(dest="plugin_command", required=True)
    p_plugin_init = p_plugin_sub.add_parser(
        "init", help="Scaffold a new plugin from the SDK template"
    )
    p_plugin_init.add_argument('--type', dest='plugin_type', choices=('source/input', 'enrichment'), default='source/input', help='SDK contract to scaffold (default: source/input)')
    p_plugin_init.add_argument(
        "name",
        help="Plugin slug (must match ^[a-z][a-z0-9-]{1,63}$)",
    )
    p_plugin_init.add_argument(
        "--dest",
        default="plugins",
        help="Directory to create the plugin under (default: plugins)",
    )
    p_plugin_init.add_argument(
        "--description",
        default=None,
        help="Human-readable plugin description",
    )
    p_plugin_init.set_defaults(func=cmd_plugin_init)

    p_storage = sub.add_parser(
        "storage-sync", help="Sync canonical JSON into storage plugin"
    )
    p_storage.add_argument("--plugin", default="duckdb-storage")
    p_storage.add_argument("--plugins-dir", default="plugins")
    p_storage.add_argument("--portfolio", default=None)
    p_storage.add_argument("--snapshots", default=None)
    p_storage.add_argument("--db-path", default=None)
    _add_workspace_options(
        p_storage, with_out_root=True, with_portfolio_name=True, with_registry=True
    )
    p_storage.set_defaults(func=cmd_storage_sync)

    p_export = sub.add_parser("export", help="Create a portable rikdom-export bundle")
    p_export.add_argument("--output", required=True, help="Path to write .zip bundle")
    p_export.add_argument("--portfolio", default=None)
    p_export.add_argument("--snapshots", default=None, action=_StoreExplicitAction)
    p_export.add_argument("--fx-history", default=None, action=_StoreExplicitAction)
    p_export.add_argument("--policy", default=None, action=_StoreExplicitAction)
    _add_workspace_options(
        p_export, with_out_root=True, with_portfolio_name=True, with_registry=True
    )
    p_export.set_defaults(func=cmd_export)

    p_verify_export = sub.add_parser(
        "verify-export", help="Verify a rikdom-export bundle checksum manifest"
    )
    p_verify_export.add_argument("--bundle", required=True)
    p_verify_export.set_defaults(func=cmd_verify_export)

    p_replay_export = sub.add_parser(
        "replay-export", help="Reproduce a captured analysis offline and restore to a fresh directory"
    )
    p_replay_export.add_argument("--bundle", required=True)
    p_replay_export.add_argument("--restore-dir", required=True)
    p_replay_export.set_defaults(func=cmd_replay_export)

    p_import_export = sub.add_parser(
        "import-export", help="Verify and import a rikdom-export bundle"
    )
    p_import_export.add_argument("--bundle", required=True)
    p_import_export.add_argument("--portfolio", default=None)
    p_import_export.add_argument("--snapshots", default=None)
    p_import_export.add_argument("--fx-history", default=None)
    p_import_export.add_argument("--policy", default=None)
    p_import_export.add_argument("--dry-run", action="store_true")
    p_import_export.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip .bak-<timestamp> backup before overwriting existing files",
    )
    _add_workspace_options(
        p_import_export,
        with_out_root=True,
        with_portfolio_name=True,
        with_registry=True,
    )
    p_import_export.set_defaults(func=cmd_import_export)

    p_migrate = sub.add_parser(
        "migrate", help="Upgrade portfolio schema to a newer version"
    )
    p_migrate.add_argument("--portfolio", default=None)
    p_migrate.add_argument(
        "--to",
        default=None,
        help="Target semver (default: current reader CURRENT_SCHEMA_VERSION)",
    )
    p_migrate.add_argument("--dry-run", action="store_true")
    p_migrate.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip writing a .bak-<timestamp> sibling before overwriting",
    )
    p_migrate.add_argument(
        "--output",
        default=None,
        help="Write migrated file here instead of overwriting --portfolio",
    )
    _add_workspace_options(p_migrate, with_portfolio_name=True, with_registry=True)
    p_migrate.set_defaults(func=cmd_migrate)

    p_migrate_policy = sub.add_parser(
        "migrate-policy", help="Upgrade policy schema to a newer version"
    )
    p_migrate_policy.add_argument("--policy", required=True)
    p_migrate_policy.add_argument(
        "--to",
        default=None,
        help="Target semver (default: current CURRENT_POLICY_SCHEMA_VERSION)",
    )
    p_migrate_policy.add_argument("--dry-run", action="store_true")
    p_migrate_policy.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip writing a .bak-<timestamp> sibling before overwriting",
    )
    p_migrate_policy.add_argument(
        "--output",
        default=None,
        help="Write migrated file here instead of overwriting --policy",
    )
    p_migrate_policy.set_defaults(func=cmd_migrate_policy)

    p_backfill = sub.add_parser(
        "backfill",
        help="Synthesize fallback exposure or cash-flow data with explicit provenance",
    )
    p_backfill_sub = p_backfill.add_subparsers(dest="backfill_command", required=True)

    def _add_common_backfill_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--portfolio", default=None)
        p.add_argument("--dry-run", action="store_true")
        p.add_argument(
            "--no-backup",
            action="store_true",
            help="Skip writing a .bak-<timestamp> sibling before overwriting",
        )
        p.add_argument(
            "--output",
            default=None,
            help="Write back-filled file here instead of overwriting --portfolio",
        )
        _add_workspace_options(p, with_portfolio_name=True, with_registry=True)

    p_backfill_exposure = p_backfill_sub.add_parser(
        "exposure",
        help="Insert single-line economic_exposure stubs for holdings missing one (heuristic, low confidence).",
    )
    _add_common_backfill_args(p_backfill_exposure)
    p_backfill_exposure.add_argument(
        "--include-catalog",
        action="store_true",
        help="Also synthesize stubs on holdings whose asset_type already carries a catalog economic_exposure (default: skip).",
    )
    p_backfill_exposure.set_defaults(func=cmd_backfill_exposure)

    p_backfill_cashflows = p_backfill_sub.add_parser(
        "cashflows",
        help="Synthesize PROJECTED interest legs and terminal principal for FIXED-rate debt holdings missing cash_flows.",
    )
    _add_common_backfill_args(p_backfill_cashflows)
    p_backfill_cashflows.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing fixed_income_profile.cash_flows (default: skip non-empty).",
    )
    p_backfill_cashflows.set_defaults(func=cmd_backfill_cashflows)

    p_workspace = sub.add_parser(
        "workspace", help="Manage multi-portfolio workspace registry"
    )
    _add_workspace_options(p_workspace, with_out_root=True, with_registry=True)
    p_workspace_sub = p_workspace.add_subparsers(
        dest="workspace_command", required=True
    )

    p_workspace_init = p_workspace_sub.add_parser(
        "init", help="Initialize portfolio registry"
    )
    _add_workspace_options(p_workspace_init, with_out_root=True, with_registry=True)
    p_workspace_init.add_argument(
        "--portfolios",
        default=",".join(DEFAULT_WORKSPACE_PORTFOLIOS),
        help="Comma-separated portfolio names (default: main,paper,retirement)",
    )
    p_workspace_init.add_argument(
        "--default-portfolio",
        default="main",
        help="Default portfolio name in registry",
    )
    p_workspace_init.add_argument(
        "--force", action="store_true", help="Overwrite existing registry"
    )
    p_workspace_init.add_argument(
        "--seed-sample",
        dest="seed_sample",
        action="store_true",
        help="Seed missing per-portfolio portfolio/snapshots files from data-sample",
    )
    p_workspace_init.add_argument(
        "--no-seed-sample",
        dest="seed_sample",
        action="store_false",
        help="Do not seed portfolio/snapshots sample files",
    )
    p_workspace_init.set_defaults(func=cmd_workspace_init, seed_sample=True)

    p_workspace_list = p_workspace_sub.add_parser(
        "list", help="List registered portfolios"
    )
    _add_workspace_options(p_workspace_list, with_out_root=True, with_registry=True)
    p_workspace_list.set_defaults(func=cmd_workspace_list)

    p_workspace_rollup = p_workspace_sub.add_parser(
        "rollup", help="Aggregate totals across portfolios in the registry"
    )
    _add_workspace_options(p_workspace_rollup, with_out_root=True, with_registry=True)
    p_workspace_rollup.add_argument(
        "--portfolios",
        default=None,
        help="Optional comma-separated portfolio names to include (default: all)",
    )
    p_workspace_rollup.set_defaults(func=cmd_workspace_rollup)

    from .market_events_cli import register_market_events_command
    register_market_events_command(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        _resolve_workspace_args(args)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        preview = args.command in ("import-statement", "activity") and (not getattr(args, "write", False) or getattr(args, "dry_run", False))
        if not preview and args.command not in ("income", "market-events", "capture-analysis", "replay-analysis", "export-analysis", "restore-analysis", "compare-analysis", "import-export"):
            _bootstrap_default_workspace(args)
        return args.func(args)
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
