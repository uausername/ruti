"""The `ruti` command line."""

from __future__ import annotations

import os

import click

from . import council as council_mod
from . import delegate as delegate_mod
from . import doctor as doctor_mod
from . import install as install_mod
from . import providers as providers_mod
from . import usage as usage_mod
from . import auto_seat as auto_seat_mod
from . import modes as modes_mod
from . import openrouter as openrouter_mod
from . import rankings as rankings_mod
from . import manager as manager_mod
from . import (jev, ledger, lmstudio, litellm_cfg, planner, quota, router, sessions, tls, ui,
               vram)
from .config import ensure_dirs, file_lock, load_dotenv


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(package_name="ruti")
def main() -> None:
    """Route implementation work to whichever model is cheapest and capable enough."""
    ensure_dirs()
    # Before any command touches the network: on a machine with intercepted TLS, this
    # is the difference between working and reporting every API key as invalid.
    tls.apply_to_environment()


# --------------------------------------------------------------------------- status


@main.command()
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def status(as_json: bool) -> None:
    """One screen: subscription budget, GPU, local models, proxy health."""
    snapshot = quota.load()
    gpu = vram.primary_gpu()
    server_up = lmstudio.server_running() if lmstudio.available() else False
    loaded = lmstudio.loaded_models() if server_up else []
    proxy_up = litellm_cfg.liveliness()
    session_id = sessions.current_session_id()
    session_disabled = sessions.is_disabled(session_id)

    payload = {
        "session": {"id": session_id, "disabled": session_disabled},
        "budget": {
            "band": snapshot.band,
            "five_hour_used_percentage": (
                None if snapshot.five_hour is None else snapshot.five_hour.used_percentage
            ),
            "seven_day_used_percentage": (
                None if snapshot.seven_day is None else snapshot.seven_day.used_percentage
            ),
            "freshness": snapshot.freshness,
            "summary": snapshot.summary(),
        },
        "gpu": None
        if gpu is None
        else {
            "name": gpu.name,
            "total_mib": gpu.total_mib,
            "free_mib": gpu.free_mib,
            "budget_mib": vram.budget_mib(gpu),
        },
        "lmstudio": {
            "server": "up" if server_up else "down",
            "loaded": [
                {"identifier": m.identifier, "key": m.key, "context": m.loaded_context,
                 "status": m.status, "queued": m.queued}
                for m in loaded
            ],
        },
        "proxy": {
            "liveliness": proxy_up,
            "models": litellm_cfg.served_models() if proxy_up else [],
            "include_wired": litellm_cfg.include_is_wired(),
        },
    }

    if as_json:
        ui.emit_json(payload)
        return

    if session_disabled:
        ui.warn("ruti is OFF for this session -- `route`/`delegate` refuse; `ruti on` to resume")

    # Budget first: it is the constraint every other line is subordinate to. Running out
    # of it stops all work, whereas a full GPU only costs an executor.
    ui.heading("Subscription budget")
    # `summary()` already opens with the band, so it is not repeated here.
    # The weekly window is part of the summary, reset and pace included.
    ui.say(f"  [head]{ui.literal(snapshot.summary())}[/head]")
    ui.say(f"  [muted]{ui.literal(quota.BAND_POLICY[snapshot.band]['guidance'])}[/muted]")

    ui.heading("GPU")
    if gpu is None:
        ui.warn("no NVIDIA GPU detected -- local model sizing is unavailable")
    else:
        ui.say(
            f"  {gpu.name}: {ui.human_mib(gpu.free_mib)} free of {ui.human_mib(gpu.total_mib)}"
            f"  (usable budget {ui.human_mib(vram.budget_mib(gpu))})"
        )

    ui.heading("LM Studio")
    # Stopped, or up with nothing loaded, is the resting state rather than a fault: the
    # proxy has no fallback, so nothing is quietly rerouted, and `ruti delegate` starts
    # the server and loads the model when a local alias is asked for. `ruti doctor`
    # says the same; the two must not disagree about whether something is wrong.
    if not server_up:
        ui.ok("server stopped -- `ruti delegate` starts it when a local alias is asked for")
    elif not loaded:
        ui.ok("server up, no model loaded -- `ruti delegate` loads one on demand")
    else:
        for model in loaded:
            ui.ok(f"{model.identifier}  ctx {model.loaded_context}  "
                  f"({model.status}, {model.queued} queued)")
            # Whether and when the card frees itself. Without this the only way to find
            # out a model is squatting on the GPU is to try to start something else and
            # have it fail.
            if model.ttl_ms:
                ui.say(f"  [muted]holds ~{planner.footprint(model)} MiB; releases it "
                       f"after {model.ttl_ms // 60000} min idle[/muted]")
            else:
                ui.warn(f"  no idle timeout -- holds the GPU until "
                        f"`ruti model unload {model.identifier}`")

    ui.heading("LiteLLM proxy")
    if proxy_up:
        ui.ok("alive: " + ", ".join(payload["proxy"]["models"]))
    else:
        ui.bad("not responding on /health/liveliness")


# --------------------------------------------------------------------------- models


@main.group(invoke_without_command=True)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def models(ctx: click.Context, as_json: bool) -> None:
    """List local models and whether they fit."""
    if ctx.invoked_subcommand is not None:
        return

    gpu = vram.primary_gpu()
    budget = vram.budget_mib(gpu) if gpu else 0
    loaded_keys = {m.key: m for m in lmstudio.loaded_models()} if lmstudio.server_running() else {}

    # Report what would fit on an *idle* card rather than what fits right now: a model
    # that is loadable after a swap must not read as permanently impossible, and the
    # currently loaded model must not appear not to fit itself.
    idle_budget = budget + sum(planner.footprint(m) for m in loaded_keys.values())

    rows = []
    for model in lmstudio.list_models():
        if model.kind != "llm":
            continue
        fit = vram.largest_fitting_context(model, idle_budget)
        rows.append(
            {
                "key": model.key,
                "size_mib": model.size_mib,
                "tool_use": model.tool_use,
                "max_context": model.max_context,
                "fits_context": fit[0] if fit else None,
                "loaded": model.key in loaded_keys,
                "loaded_context": loaded_keys[model.key].loaded_context if model.key in loaded_keys else None,
                "identifier": planner.identifier_for(model.key),
            }
        )

    if as_json:
        ui.emit_json({"budget_mib": budget, "models": rows})
        return

    grid = ui.table("MODEL", "SIZE", "TOOLS", "MAX CTX", "FITS AT", "STATE")
    for row in rows:
        fits = str(row["fits_context"]) if row["fits_context"] else "[bad]does not fit[/bad]"
        state = (
            f"[ok]loaded @ {row['loaded_context']}[/ok]" if row["loaded"] else "[muted]on disk[/muted]"
        )
        grid.add_row(
            row["key"],
            ui.human_mib(row["size_mib"]),
            "[ok]yes[/ok]" if row["tool_use"] else "[bad]NO[/bad]",
            str(row["max_context"]),
            fits,
            state,
        )
    ui.console.print(grid)

    usable = [r for r in rows if r["tool_use"] and r["fits_context"]]
    if not usable:
        ui.warn("no model on disk both fits this GPU and does structured tool calls -- "
                "delegation to a local model is not possible until you download one that does")

    # Say plainly whether co-residency is even reachable, instead of implying the
    # planner deliberates over it when the hardware forecloses it.
    fitting = sorted((r["size_mib"] for r in rows if r["fits_context"]))
    if len(fitting) >= 2 and sum(fitting[:2]) > budget:
        ui.say("[muted]note: no two of these fit at once; `ruti model use` will always swap[/muted]")


@models.command("sync")
@click.option("--json", "as_json", is_flag=True)
def models_sync(as_json: bool) -> None:
    """Regenerate the LiteLLM model list from what is on disk."""
    entries, names = [], []
    for model in lmstudio.list_models():
        if model.kind != "llm":
            continue
        identifier = planner.identifier_for(model.key)
        entries.append(litellm_cfg.local_entry(identifier))
        names.append(identifier)

    litellm_cfg.write_generated(entries)
    wired = litellm_cfg.wire_include()
    # OpenCode only offers models its own config declares, so a model that is served by
    # the proxy but missing here fails under `opencode` with an opaque server error.
    # From disk, not the proxy: it has not reloaded what was just written.
    written = litellm_cfg.sync_opencode(litellm_cfg.declared_models())

    if as_json:
        ui.emit_json({"models": names, "include_added": wired,
                      "opencode_updated": [str(p) for p in written]})
        return
    ui.ok(f"wrote {len(names)} local entries: {', '.join(names)}")
    ui.ok(f"updated {len(written)} OpenCode config(s) with every routable alias")
    if wired:
        ui.ok("added the `include:` line to config.yaml -- restart the proxy once to pick it up")
    else:
        ui.say("[muted]config.yaml already includes the generated file[/muted]")


# ---------------------------------------------------------------------------- model


@main.group()
def model() -> None:
    """Load and unload local models."""


@model.command("use")
@click.argument("key")
@click.option("--context", "-c", type=int, default=None, help="Preferred context window.")
@click.option("--min-context", type=int, default=vram.CONTEXT_FLOOR,
              help="Refuse rather than load below this window.")
@click.option("--ttl", type=int, default=lmstudio.DEFAULT_TTL_SECONDS, show_default=True,
              help="Auto-unload after N idle seconds; 0 to stay resident indefinitely.")
@click.option("--dry-run", is_flag=True, help="Show the plan without executing it.")
@click.option("--json", "as_json", is_flag=True)
def model_use(key: str, context: int | None, min_context: int, ttl: int | None,
              dry_run: bool, as_json: bool) -> None:
    """Make KEY resident, loading alongside or swapping as memory allows."""
    catalog = {m.key: m for m in lmstudio.list_models()}
    if key not in catalog:
        raise click.ClickException(
            f"{key!r} is not downloaded. Available: {', '.join(sorted(catalog))}"
        )

    if not lmstudio.server_running():
        ui.warn("LM Studio server was down; starting it")
        lmstudio.start_server()

    # Held across plan and execute: two sessions swapping at once would interleave
    # loads and unloads and thrash the card.
    with file_lock("model-swap", timeout=180.0):
        plan = planner.plan_load(catalog[key], preferred_context=context, min_context=min_context)

        if as_json and dry_run:
            ui.emit_json({"action": plan.action, "context": plan.context,
                          "evict": [v.identifier for v in plan.evict],
                          "reasons": plan.reasons, "deficit_mib": plan.deficit_mib})
            return

        for reason in plan.reasons:
            (ui.warn if plan.action == "refuse" else ui.say)(f"  {reason}")

        if not plan.ok:
            raise click.ClickException(f"cannot load {key!r}")
        if dry_run:
            ui.ok(f"plan: {plan.action} at context {plan.context}")
            return

        report = planner.execute(plan, ttl_seconds=ttl or None)

    if report.get("spilled"):
        ui.warn("measured VRAM is well under the prediction while the card is full -- "
                "part of the model is probably in shared system memory and will be slow")

    if as_json:
        ui.emit_json(report)
        return

    if report["action"] == "noop":
        ui.ok(f"{report['identifier']} already loaded at {report['context']}")
    else:
        ui.ok(
            f"{report['identifier']} loaded at {report['context']} in {report['load_seconds']}s"
            f"  (predicted {ui.human_mib(report['predicted_mib'])},"
            f" measured {ui.human_mib(report['measured_mib'])})"
        )
        if report["evicted"]:
            ui.say(f"  [muted]unloaded: {', '.join(report['evicted'])}[/muted]")


@main.command()
@click.option("--days", type=float, default=None, help="Only count the last N days.")
@click.option("--routes", is_flag=True,
              help="List each ranking instead: what was recommended, what was ruled out "
                   "and why, and what came of it.")
@click.option("--limit", type=int, default=15, show_default=True,
              help="With --routes: how many of the latest rankings to show.")
@click.option("--host", type=click.Choice(["all", "claude", "codex"]), default=None,
              help="Filter manager history; defaults to codex for Codex, all otherwise.")
@click.option("--json", "as_json", is_flag=True)
def report(days: float | None, routes: bool, limit: int, host: str | None, as_json: bool) -> None:
    """Show what delegation has actually bought you."""
    events = ledger.read_events(since_days=days)
    selected_host = host or ("codex" if sessions.current_host() == "codex" else "all")
    if selected_host != "all":
        events = ledger.for_host(events, selected_host)
    if routes:
        _report_routes(ledger.route_history(events, limit=limit or None), as_json)
        return
    stats = ledger.summarise(events, reviewed_only=selected_host == "codex")

    if as_json:
        ui.emit_json(stats)
        return
    if not events:
        ui.say("[muted]nothing recorded yet -- the ledger fills as you delegate[/muted]")
        return

    d = stats["delegations"]
    w, t, s = stats["work_offloaded"], stats["transcript_contained"], stats["sessions"]

    ui.heading("Delegations")
    if not d["total"]:
        ui.say("  [muted]none yet[/muted]")
    else:
        ui.say(f"  {d['total']} run, {d['failed']} failed")
        if d["substituted"]:
            ui.warn(f"  {d['substituted']} were silently answered by a fallback provider "
                    "-- work you routed locally did not stay local")
        grid = ui.table("TIER", "RUNS", "FAILED", "TOTAL TIME", "LINES WRITTEN")
        for tier, entry in sorted(d["by_tier"].items()):
            grid.add_row(tier, str(entry["runs"]), str(entry["failed"]),
                         f"{entry['seconds']:.0f}s", f"{entry['lines']:,}")
        ui.console.print(grid)

    _report_money(stats["money"])

    review = stats["review"]
    ui.heading("Reviewed results")
    ui.say(f"  {review['accepted']} accepted, {review['rejected']} rejected, "
           f"{review['unreviewed']} unreviewed")
    if selected_host == "codex":
        ui.say(f"  accepted runs: {review['accepted_run_seconds']:.1f}s; "
               f"{review['accepted_lines_in_changed_files']} lines in changed files")
        ui.say("  [muted]Codex subscription savings: unknown. File lines and runner time "
               "do not measure subscription savings or review effort.[/muted]")
        return

    ui.heading("Work the manager did not have to type")
    ui.say(f"  [ok]{w['lines_written']:,} lines written by delegates[/ok]  "
           f"[muted](~{w['approx_tokens']:,} tokens at {ledger.TOKENS_PER_LINE}/line)[/muted]")
    ui.say("  [muted]had the manager written these, every line would have passed through "
           "its context as tool input[/muted]")
    if w.get("discarded_lines"):
        ui.say(f"  [warn]{w['discarded_lines']:,} further lines came from runs that failed "
               f"and are not counted[/warn]")
    if w.get("files"):
        shown = ", ".join(w["files"][:8])
        more = f" (+{len(w['files']) - 8} more)" if len(w["files"]) > 8 else ""
        ui.say(f"  [muted]written by delegates: {shown}{more}[/muted]")
    ui.say("  [muted]an upper bound: a run counts as successful when the process exited "
           "cleanly and any Python it wrote parses, which is weaker than the work being "
           "usable[/muted]")

    ui.heading("Delegate transcript kept in logs")
    ui.say(f"  emitted {t['delegate_output_bytes'] / 1024:.0f} KB, "
           f"summarised to {t['summary_bytes'] / 1024:.0f} KB, "
           f"[ok]{t['bytes'] / 1024:.0f} KB never read[/ok]")
    ui.say("  [muted]measurement corrected an assumption here: opencode's own output is "
           "terse, so containing it saves far less than the generated code does[/muted]")

    r = stats["routes"]
    if r["total"]:
        ui.heading("Routing")
        ui.say(f"  {r['total']} ranking(s) requested: [ok]{r['followed']} followed[/ok], "
               f"{r['recommended_self']} kept on Claude (in session or a subagent), "
               + (f"[warn]{r['ignored']} ignored[/warn]" if r["ignored"] else "0 ignored")
               + (f", {r['declined']} declined with a reason" if r.get("declined") else ""))
        if r["ignored"]:
            ui.say("  [muted]ignored means the ranking named a delegate and no delegation "
                   "to it followed in that session[/muted]")
        ui.say("  [muted]each one, with what was ruled out and why: "
               "`ruti report --routes`[/muted]")

    ui.heading("Window utilisation per session")
    if s["with_usable_quota_readings"] < 2:
        ui.say(f"  [muted]{s['seen']} session(s) seen, {s['with_usable_quota_readings']} with "
               "usable readings at both ends. Needs a few more before the comparison "
               "means anything.[/muted]")
    else:
        with_d = s["mean_five_hour_spend_with_delegation"]
        without = s["mean_five_hour_spend_without"]
        ui.say(f"  delegating    : {with_d:.1f} points per session  ({s['counted_with']} sessions)"
               if with_d is not None else "  delegating    : no data yet")
        ui.say(f"  not delegating: {without:.1f} points per session  ({s['counted_without']} sessions)"
               if without is not None else "  not delegating: no data yet")
    if s["spanning_a_reset_excluded"]:
        ui.say(f"  [muted]{s['spanning_a_reset_excluded']} session(s) excluded for spanning a "
               "window reset[/muted]")

    ui.say("")
    ui.say("[muted]The two figures above are direct measurements. The utilisation numbers are "
           "not: the same window is shared with every other project, and no counterfactual "
           "was ever run, so they are observations rather than attribution.[/muted]")


# How many ruled-out executors a ranking lists before summarising the rest.
ROUTES_REJECTED_SHOWN = 5


def _report_routes(rows: list[dict], as_json: bool) -> None:
    """One block per ranking: the pick, the runners-up, what was ruled out, the outcome."""
    import time

    if as_json:
        ui.emit_json({"routes": rows})
        return
    if not rows:
        ui.say("[muted]no rankings recorded -- `ruti route` records one each time it is "
               "asked (except with --probe)[/muted]")
        return

    this_session = sessions.current_session_id()
    for row in rows:
        when = time.strftime("%m-%d %H:%M", time.localtime(row.get("at", 0)))
        modes = modes_mod.active_summary(row.get("modes") or {})
        ui.say("")
        ui.say(f"[head]{when}[/head]  {row.get('kind') or '?'}, {row.get('files', '?')} "
               f"file(s), ~{row.get('loc', '?')} loc  [muted]{row.get('band') or '?'}"
               + (f", {modes}" if modes else "")
               + (", this session" if this_session and row.get("session") == this_session
                  else "") + "[/muted]")
        ui.say(f"  -> {row.get('recommended') or 'nothing eligible'}   "
               + _route_outcome_text(row))

        ranked = row.get("ranked")
        if ranked is None:
            # Recorded before the alternatives were logged.
            ui.say(f"     [muted]{row.get('eligible', '?')} eligible; alternatives were "
                   "not recorded then[/muted]")
            continue
        runners_up = [f"{r['executor']} {r['score']:.2f}" for r in ranked[1:]]
        if runners_up:
            ui.say(f"     [muted]next: {', '.join(runners_up)}[/muted]")
        rejected = row.get("rejected") or []
        for entry in rejected[:ROUTES_REJECTED_SHOWN]:
            ui.say(f"     [bad]x[/bad] {entry['executor']}: "
                   f"[muted]{ui.literal(entry['reason'])}[/muted]")
        if len(rejected) > ROUTES_REJECTED_SHOWN:
            ui.say(f"     [muted]... {len(rejected) - ROUTES_REJECTED_SHOWN} more ruled out "
                   "(`--json` lists them all)[/muted]")


def _route_outcome_text(row: dict) -> str:
    """`[ok]delegated 14:05, answered by X, ok, 42 s, $0.0012[/ok]` and the like."""
    import time

    def run(entry: dict) -> str:
        when = time.strftime("%H:%M", time.localtime(entry.get("at", 0)))
        requested = str(entry.get("model") or "?").split("/")[-1]
        answered = entry.get("model_effective")
        who = (f"{requested}, answered by {answered}"
               if answered and answered != "unknown" else requested)
        state = ("SUBSTITUTED" if entry.get("substituted")
                 else "ok" if entry.get("ok") else "FAILED")
        cost = entry.get("cost_usd")
        price = (f"${cost:.4f}" + ("" if entry.get("cost_complete") else "+")
                 if cost is not None else "price unknown")
        return f"{when} {who}, {state}, {entry.get('duration_s', '?')} s, {price}"

    outcome = row.get("outcome")
    instead = row.get("instead") or []
    if outcome == "followed":
        delegation = row["delegation"]
        colour = "ok" if delegation.get("ok") and not delegation.get("substituted") else "bad"
        tries = row.get("attempts") or 1
        return (f"[{colour}]delegated{f' ({tries} attempts, latest)' if tries > 1 else ''} "
                f"{run(delegation)}[/{colour}]")
    if outcome == "in_session":
        # ruti sees delegations, not how the manager did the rest -- so this says what
        # was recommended, never that it was done.
        recommended = row.get("recommended") or ""
        if not recommended:
            text = "[muted]nothing was eligible[/muted]"
        elif recommended in ("claude:self", "codex:self"):
            text = "[muted]recommended writing it in session[/muted]"
        else:
            text = (f"[muted]recommended a {recommended.split(':')[-1]} subagent "
                    "(ruti does not see subagents)[/muted]")
        if instead:
            text += f"; [warn]delegated anyway: {run(instead[-1])}[/warn]"
        return text
    if outcome == "instead":
        return f"[warn]delegated elsewhere: {run(instead[-1])}[/warn]"
    return "[warn]not delegated[/warn]"


def _report_money(money: dict) -> None:
    ui.heading("Money")
    if not money["by_provider"]:
        ui.say("  [muted]no delegations[/muted]")
        return
    if not money["counted"]:
        ui.warn("  money is not counted: no remote delegation here carries a price its "
                "provider stated")
        ui.say("  [muted]ruti records cost only from the provider's own response (OpenRouter "
               "states it per request); runs from before this was tracked, and providers "
               "that state no price, are counted as runs but not as money[/muted]")
    grid = ui.table("PROVIDER", "RUNS", "COSTED", "USD")
    for provider, row in sorted(money["by_provider"].items()):
        costed = f"{row['costed_runs']}/{row['runs']}"
        usd = f"${row['usd']:.4f}" if row["costed_runs"] else "[muted]not counted[/muted]"
        grid.add_row(provider, str(row["runs"]),
                     costed if row["costed_runs"] == row["runs"] else f"[warn]{costed}[/warn]",
                     usd)
    ui.console.print(grid)
    if money["counted"] and money["uncosted_runs"]:
        ui.say(f"  [warn]{money['uncosted_runs']} run(s) carry no stated price -- the total "
               f"is a lower bound[/warn]")
    if money["by_model"]:
        grid = ui.table("MODEL THAT ACTUALLY ANSWERED", "RUNS", "REQUESTS", "USD")
        ranked = sorted(money["by_model"].items(),
                        key=lambda item: (item[1]["usd"] or 0.0, item[1]["requests"]),
                        reverse=True)
        for model, row in ranked:
            grid.add_row(ui.literal(model), str(row["runs"]), str(row["requests"]),
                         f"${row['usd']:.4f}" if row["usd"] is not None
                         else "[muted]not stated[/muted]")
        ui.console.print(grid)


@main.command()
@click.option("--apply", "do_apply", is_flag=True, help="Write the changes, not just show them.")
@click.option("--host", type=click.Choice(["claude", "codex"]), default="claude")
@click.option("--native-hooks", is_flag=True, help="Opt in to Codex native hooks; requires /hooks trust.")
def install(do_apply: bool, host: str, native_hooks: bool) -> None:
    """Preview or install host guidance and optional native Codex hooks."""
    if native_hooks and host != "codex":
        raise click.UsageError("--native-hooks requires --host codex")
    try:
        changes = install_mod.codex_plan() if host == "codex" else install_mod.plan()
        if native_hooks:
            from . import codex_install
            changes += codex_install.plan()
    except (RuntimeError, ValueError, OSError) as exc:
        raise click.ClickException(str(exc))

    if not changes:
        ui.ok("everything is already installed and current")
        return

    for label, path, before, after in changes:
        ui.heading(f"{label}  [muted]{ui.literal(str(path))}[/muted]")
        rendered = install_mod.diff(label, before, after)
        if not rendered:
            ui.say("  [muted](new file)[/muted]")
            continue
        for line in rendered.splitlines()[:40]:
            style = "ok" if line.startswith("+") else "bad" if line.startswith("-") else "muted"
            ui.say(f"  [{style}]{ui.literal(line)}[/{style}]")

    if not do_apply:
        ui.say("")
        ui.say("[muted]this was a preview -- rerun with `--apply` to write it[/muted]")
        return

    for note in install_mod.apply(changes):
        ui.ok(note)
    if host == "codex":
        ui.say("Codex guidance takes effect in the next session.")
        if native_hooks:
            ui.say("Open /hooks in Codex and review/trust the exact Ruti definitions. "
                   "Installation does not grant trust or change approval permissions.")
        return
    ui.say("")
    ui.say("[muted]the status line and hooks take effect in the next Claude Code session; "
           "run `/hooks` there to confirm they parsed[/muted]")


# ------------------------------------------------------------------------- on / off


@main.group("codex")
def codex_group() -> None:
    """Inspect native hook receipts without running models or granting trust."""


@codex_group.command("status")
@click.option("--json", "as_json", is_flag=True)
def codex_status(as_json: bool) -> None:
    from .hooks.codex import runtime_status
    data = {"session": sessions.current_session_id(), "runtime": runtime_status(),
            "trust_verified": False,
            "note": "Runtime receipt is historical; review current definitions in Codex /hooks."}
    if as_json:
        ui.emit_json(data)
    else:
        ui.say(str(data))


@codex_group.command("pending")
@click.option("--json", "as_json", is_flag=True)
def codex_pending(as_json: bool) -> None:
    from .hooks.codex import pending_handoffs
    data = {"handoffs": pending_handoffs(), "automatic_spawn": False}
    if as_json:
        ui.emit_json(data)
    else:
        ui.say(str(data))


@main.group("worktree")
def worktree_commands() -> None:
    """Review and import an isolated delegate's exported patch."""


@worktree_commands.command("apply")
@click.option("--run", "run_id", required=True)
@click.option("--dir", "directory", type=click.Path(exists=True), default=".")
@click.option("--json", "as_json", is_flag=True)
def worktree_apply(run_id: str, directory: str, as_json: bool) -> None:
    """Apply a reviewed patch, refusing changed HEAD, tampering and conflicts."""
    import re
    from pathlib import Path
    from . import proc, worktrees

    if not re.fullmatch(r"[0-9a-f]{8,64}", run_id):
        raise click.ClickException("invalid run ID")
    manifest = delegate_mod.LOG_DIR / f"worktree-{run_id}.json"
    try:
        applied = worktrees.apply_saved(manifest, Path(directory))
    except (RuntimeError, ValueError, OSError, proc.ToolTimeout) as exc:
        raise click.ClickException(str(exc)) from exc
    ledger.record("worktree_apply", run_id=run_id, applied=applied, directory=str(Path(directory).resolve()))
    if as_json:
        ui.emit_json({"run_id": run_id, "applied": applied})
    else:
        ui.say("patch applied; source index unchanged" if applied else "patch is empty; nothing to apply")


@main.group("operator")
def operator_commands() -> None:
    """Deterministic operator services for the Harness -> master -> Codex chain."""


@operator_commands.command("check")
@click.option("--worktree", required=True, help="Codex worker worktree name, e.g. codex-dco.")
@click.argument("command")
@click.option("--json", "as_json", is_flag=True)
def operator_check(worktree: str, command: str, as_json: bool) -> None:
    """Would the approver answer this command with "yes, once"? Exit 1 if not."""
    from .operator import policy

    d = policy.decide(command, worktree)
    if as_json:
        ui.emit_json({"allowed": d.allowed, "reason": d.reason})
    else:
        ui.say(("ALLOW  " if d.allowed else "REFUSE ") + d.reason)
    raise SystemExit(0 if d.allowed else 1)


@operator_commands.command("approve")
@click.option("--once", is_flag=True, help="One pass over the tmux panes, then exit.")
@click.option("--interval", type=float, default=5.0, show_default=True)
@click.option("--no-require-master", is_flag=True,
              help="Approve even when no master Claude harness is alive (not recommended).")
def operator_approve(once: bool, interval: float, no_require_master: bool) -> None:
    """Answer safe Codex run-command prompts in tmux (WSL), logging every decision."""
    from .operator.approver import Approver

    approver = Approver(require_master=not no_require_master)
    if once:
        for row in approver.scan():
            ui.emit_json(row)
        return
    approver.loop(interval)


@operator_commands.command("permission-hook")
@click.option("--install", is_flag=True, help="Add the hook to ~/.codex/hooks.json (trust it once in /hooks).")
def operator_permission_hook(install: bool) -> None:
    """Answer Codex PermissionRequest hooks from the exact command (run by Codex itself)."""
    from .operator import permission

    if install:
        ui.emit_json(permission.install_hook())
        return
    raise SystemExit(permission.main())


@operator_commands.group("guard")
def operator_guard() -> None:
    """The trusted copy of the HACCP Codex edit guard (one hook for every worktree)."""


@operator_guard.command("sync")
@click.option("--repo", default="/mnt/c/mycode/haccp", show_default=True)
@click.option("--ref", default="origin/main", show_default=True)
def operator_guard_sync(repo: str, ref: str) -> None:
    """Copy codex_guard.py + protect_rules.py from REPO@REF (committed bytes) into the trusted folder."""
    from .operator import guard

    ui.emit_json(guard.sync(repo, ref))


@operator_guard.command("install-hook")
def operator_guard_install_hook() -> None:
    """Add the shim as PreToolUse group 0 in ~/.codex/hooks.json (trust it once in Codex /hooks)."""
    from .operator import guard

    ui.emit_json(guard.install_hook())


@operator_guard.command("status")
@click.option("--repo", default=None)
@click.option("--ref", default=None)
def operator_guard_status(repo: str | None, ref: str | None) -> None:
    """Intact, current with the ref, and wired into Codex? Exit 1 if not."""
    from .operator import guard

    s = guard.status(repo, ref)
    ui.emit_json(s)
    raise SystemExit(0 if s.get("ok") else 1)


@operator_commands.command("gc")
@click.option("--repo", default=None, help="Default: /mnt/c/mycode/haccp in WSL, C:/mycode/haccp on Windows.")
@click.option("--keep", multiple=True, default=("haccp-master",), show_default=True,
              help="Substring of worktree paths never to remove (repeatable).")
@click.option("--apply", "do_apply", is_flag=True, help="Remove the removable ones (default: list only).")
@click.option("--sizes", is_flag=True,
              help="Also sum each removable worktree's size (slow from WSL: minutes for 20+ worktrees).")
@click.option("--json", "as_json", is_flag=True)
def operator_gc(repo: str | None, keep: tuple[str, ...], do_apply: bool, sizes: bool, as_json: bool) -> None:
    """List (or --apply: remove) finished agent worktrees under .ruti/."""
    import os

    from .operator import gc

    repo = repo or ("C:/mycode/haccp" if os.name == "nt" else "/mnt/c/mycode/haccp")
    live = gc.live_folders()
    if live is None:
        raise click.ClickException("cannot read `harness ps`; refusing to judge which worktrees are live")
    entries = gc.plan(repo, live=live, keep=list(keep), sizes=sizes)
    rows = [{"path": e.path, "branch": e.branch, "removable": e.removable, "safe": e.safe,
             "keep": e.keep, "size_mb": e.size_mb} for e in entries]
    result = {"removable": sum(r["removable"] for r in rows),
              "kept": sum(not r["removable"] for r in rows),
              "size_mb": round(sum(r["size_mb"] or 0 for r in rows if r["removable"]), 1),
              "worktrees": rows}
    if do_apply:
        result["applied"] = gc.apply(repo, entries)
    if as_json:
        ui.emit_json(result)
        return
    for r in rows:
        mark = "REMOVE" if r["removable"] else "keep  "
        why = r["safe"] if r["removable"] else "; ".join(r["keep"])
        size = f"{r['size_mb']:>8.1f} MB" if r["size_mb"] is not None else " " * 11
        ui.say(f"{mark} {size}  {r['path'].rsplit('/', 1)[-1]:<45} {why}")
    size = f" ({result['size_mb']} MB)" if sizes else ""
    ui.say(f"\n{result['removable']} removable{size}, {result['kept']} kept"
           + ("" if do_apply else " -- dry run; --apply to remove"))


@operator_commands.command("trust")
@click.argument("folders", nargs=-1)
def operator_trust(folders: tuple[str, ...]) -> None:
    """Pre-accept Claude's folder-trust screen: FOLDERS, or every repo/worktree/harness folder."""
    import os

    from .operator import trust

    if folders:
        added = trust.trust_everywhere([os.path.abspath(f) for f in folders])
    else:
        added = trust.sweep()
    ui.emit_json({"added": added, "count": sum(len(v) for v in added.values())})


@operator_commands.command("quota")
@click.option("--max-parallel", type=int, default=4, show_default=True)
def operator_quota(max_parallel: int) -> None:
    """Claude and Codex quota, and whether one more Codex worker may start (exit 1 if not)."""
    from .operator import quota

    g = quota.gate(live_codex=quota.live_codex_count(), max_parallel=max_parallel)
    ui.emit_json(g)
    raise SystemExit(0 if g["ok"] else 1)


@operator_commands.command("prepare")
@click.argument("name")
@click.option("--repo", default="/mnt/c/mycode/haccp", show_default=True)
@click.option("--harness-dir", default=None, help="Default: the newest .ruti/harness-local-*.")
@click.option("--base", default="main", show_default=True)
@click.option("--branch", default=None, help="Create this branch instead of a detached HEAD.")
@click.option("--model", default=None)
@click.option("--effort", default=None)
@click.option("--ignore-quota", is_flag=True)
@click.option("--max-parallel", type=int, default=4, show_default=True)
@click.option("--allow-no-guard", is_flag=True, help="Prepare even if the trusted guard is not ready.")
def operator_prepare(name: str, repo: str, harness_dir: str | None, base: str, branch: str | None,
                     model: str | None, effort: str | None, ignore_quota: bool, max_parallel: int,
                     allow_no_guard: bool) -> None:
    """Create a Codex worker worktree ready to run: LF, relative gitdir, profile, receipt."""
    from .operator.prepare import PrepareError, prepare

    try:
        ui.emit_json(prepare(name, repo=repo, harness_dir=harness_dir, base=base, branch=branch,
                             model=model, effort=effort, ignore_quota=ignore_quota,
                             max_parallel=max_parallel, allow_no_guard=allow_no_guard))
    except PrepareError as exc:
        raise click.ClickException(str(exc)) from exc


@operator_commands.command("resume-at")
@click.option("--after", default="quota", show_default=True,
              help="When to resume: +90m, +2h, an ISO time (UTC if no zone), an epoch, "
                   "`quota` (the reset of a spent Claude window, else now), or `codex` "
                   "(the reset of the Codex window that blocks new workers, else now).")
@click.option("--checkpoint", type=click.Path(), help="The checkpoint file the next master reads.")
@click.option("--reason", default="pause", show_default=True)
@click.option("--manual", is_flag=True, help="Do not wake automatically; a person resumes.")
@click.option("--cancel", is_flag=True, help="Drop the pending request.")
@click.option("--harness-id", help="The master harness (default: this one, from `harness ps`).")
@click.option("--folder", help="The master's folder (default: the current directory).")
@click.option("--model", default="sonnet", show_default=True,
              help="Model for a fresh master (sonnet since 2026-11-17: the Claude week is the scarce budget).")
def operator_resume_at(after: str, checkpoint: str | None, reason: str, manual: bool, cancel: bool,
                       harness_id: str | None, folder: str | None, model: str) -> None:
    """Master: record when and from which checkpoint to resume, before ending the turn."""
    import os
    import time as _time

    from .operator import waker

    w = waker.Waker()
    if cancel:
        req = w.load() or {}
        if req.get("status") == "pending":
            req["status"] = "cancelled"
            w.save(req)
        w.log("cancelled")
        ui.emit_json({"status": "cancelled"})
        return
    folder = (folder or os.getcwd()).rstrip("/")
    if not harness_id:
        rows = w.harnesses() or []
        mine = [r for r in rows if r.get("self")] or [
            r for r in rows if "claude" in str(r.get("agent", "")).lower()
            and str(r.get("folder", "")).rstrip("/") == folder]
        if len(mine) != 1:
            raise click.ClickException("cannot tell which harness is the master; pass --harness-id")
        harness_id, folder = mine[0]["id"], str(mine[0]["folder"]).rstrip("/")
    if not manual and not checkpoint:
        raise click.UsageError("--checkpoint is required unless --manual")
    now = _time.time()
    if after == "codex":  # wait for the Codex window that blocks new workers
        from .operator import quota as quota_mod

        when = quota_mod.block(quota_mod.codex_reading(now=now), quota_mod.CODEX_LIMITS, now) or now
    else:
        when = waker.parse_after(after, now, waker.load_quota())
    req = waker.request(harness_id=harness_id, folder=folder,
                        checkpoint=os.path.abspath(checkpoint) if checkpoint else "",
                        after=when, reason=reason, mode="manual" if manual else "auto",
                        model=model, now=now)
    w.save(req)
    w.log("requested", **{k: req[k] for k in ("harness_id", "after", "mode", "reason", "checkpoint")})
    ui.emit_json({**req, "after_iso": _time.strftime("%Y-%m-%dT%H:%M:%S%z", _time.localtime(when))})


@operator_commands.command("wake")
@click.option("--once", is_flag=True, help="One check, then exit.")
@click.option("--interval", type=float, default=60.0, show_default=True)
def operator_wake(once: bool, interval: float) -> None:
    """Resume the master when its `resume-at` request is due (WSL service)."""
    from .operator.waker import Waker

    w = Waker()
    if once:
        ui.emit_json(w.tick() or {"event": "nothing due", "request": w.load()})
        return
    w.loop(interval)


@operator_commands.command("tell-master")
@click.argument("text")
@click.option("--folder", help="The master's folder (default: the live haccp-master-* Claude harness).")
@click.option("--when-idle", is_flag=True, help="Wait until the master is idle (needed for /model, /effort).")
@click.option("--wait", "wait_s", type=float, default=1800.0, show_default=True)
def operator_tell_master(text: str, folder: str | None, when_idle: bool, wait_s: float) -> None:
    """Administrator: paste a message (or a slash command) into the master's Claude pane."""
    from .operator import admin

    try:
        ui.emit_json(admin.tell_master(text, folder=folder, when_idle=when_idle, wait_s=wait_s))
    except admin.TellError as exc:
        raise click.ClickException(str(exc)) from exc


@operator_commands.command("ysk")
@click.option("--all", "show_all", is_flag=True, help="Every collected card, not only unread ones.")
@click.option("--mark-read", is_flag=True, help="Mark everything shown as read.")
def operator_ysk(show_all: bool, mark_read: bool) -> None:
    """Administrator: "You should know" cards from WSL sessions (the master's pane nobody reads)."""
    from .operator import admin
    from .operator.waker import Waker

    d = Waker()._dir()
    feed, mark = d / "ysk.jsonl", d / "ysk.read"
    admin.collect_ysk(feed)
    rows = admin.unread_ysk(feed, mark if not show_all else d / "ysk.none")
    if mark_read:
        admin.mark_read(feed, mark)
    ui.emit_json({"cards": rows, "count": len(rows)})


def _session_or_die() -> str:
    session_id = sessions.current_session_id()
    if not session_id:
        raise click.ClickException(
            "no session identity -- run inside Codex or Claude Code, "
            "or set RUTI_SESSION_ID and RUTI_HOST"
        )
    return session_id


@main.command()
def off() -> None:
    """Disable `route`/`delegate` for the current host session only."""
    session_id = _session_or_die()
    sessions.set_disabled(session_id, True)
    ui.ok(f"ruti disabled for this session ({session_id[:8]}) -- "
          "`route` and `delegate` will refuse until `ruti on`")


@main.command()
def on() -> None:
    """Re-enable `route`/`delegate` for the current host session."""
    session_id = _session_or_die()
    was_disabled = sessions.is_disabled(session_id)
    sessions.set_disabled(session_id, False)
    if was_disabled:
        ui.ok("ruti re-enabled for this session")
    else:
        ui.say("[muted]ruti was already enabled for this session[/muted]")


@main.group("quota")
def quota_group() -> None:
    """The subscription window readings ruti keeps."""


@quota_group.command("reset")
@click.argument("which", type=click.Choice(["week", "five-hour", "all"]), default="week")
def quota_reset(which: str) -> None:
    """Forget a window's stored reading, e.g. after the weekly limit was reset early.

    ruti ignores a lower reading of a window it already holds, since usage never falls
    inside one. A drop of 25 points or more is taken as an early reset by itself; a
    smaller one needs this. The next status-line repaint (after your next message) is
    then taken as it is."""
    names = {"week": ("seven_day",), "five-hour": ("five_hour",),
             "all": ("five_hour", "seven_day")}[which]
    dropped = quota.forget(*names)
    if dropped:
        ui.ok(f"forgot {', '.join(dropped)}; the next message refills it from the status line")
    else:
        ui.say("  nothing stored for that window")


# ------------------------------------------------------------------------ seat auto


@main.group("seat")
def seat_group() -> None:
    """Letting the session change its own model and effort (the `ruti-seat` mod)."""


@seat_group.command("mode")
@click.argument("value", type=click.Choice(auto_seat_mod.MODES), required=False)
def seat_mode(value: str | None) -> None:
    """`on` applies the manager's advice, `shadow` only journals it, `off` does neither."""
    if value is None:
        ui.say(f"  auto seat : {auto_seat_mod.mode()}")
        return
    auto_seat_mod.set_mode(value)
    ui.ok(f"auto seat: {value}")


@seat_group.command("plan")
@click.option("--session", "session_id", default=None,
              help="The session's id (the mod passes it; its environment has none).")
@click.option("--json", "as_json", is_flag=True, default=True)
def seat_plan(session_id: str | None, as_json: bool) -> None:
    """What the session should do about its seat for the prompt on stdin."""
    # The mod writes UTF-8; sys.stdin would decode it with the console code page
    # (cp1251 here), doubling every Cyrillic letter and handing jev mojibake.
    prompt = click.get_binary_stream("stdin").read().decode("utf-8", errors="replace")
    ui.emit_json(auto_seat_mod.plan(session_id or sessions.current_session_id() or "", prompt))


@seat_group.command("review")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def seat_review(as_json: bool) -> None:
    """Check the model-switch threshold against what the five-hour window charges."""
    from . import window_review

    # Only a review the hook asked for is recorded; one run early to have a look leaves
    # the reminder where it was.
    was_due = window_review.due()
    result = window_review.review()
    if was_due:
        window_review.settle(result)
    if as_json:
        ui.emit_json(result)
    else:
        ui.say(window_review.format_review(result))


# --------------------------------------------------------------------- show / hide

_VIEW_CHOICES = {"all": modes_mod.VIEW_ALL, "1": 1, "2": 2, "0": 0, "none": 0}


@main.command("show")
@click.argument("what", type=click.Choice([*_VIEW_CHOICES, "toggle"]), required=False)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def show(what: str | None, as_json: bool) -> None:
    """How much of ruti's status line this session shows: `all` (three lines), `2`, `1`
    (the budget line only) or `none`; `toggle` hides it, or brings all of it back. Without
    an argument, says what it is now."""
    session_id = _session_or_die()
    if what == "toggle":
        what = "all" if modes_mod.view(session_id) == 0 else "none"
    if what is not None:
        modes_mod.set_view(session_id, _VIEW_CHOICES[what])
    lines = modes_mod.view(session_id)
    if as_json:
        ui.emit_json({"session": session_id, "lines": lines, "hidden": lines == 0})
    elif what is None:
        ui.say(f"  status line : {'hidden' if lines == 0 else f'{lines} of 3 lines'}")
    else:
        ui.ok(f"status line: {what} -- repaints within a few seconds")


@main.command("hide")
def hide() -> None:
    """Hide ruti's status line for this session; `ruti show all` brings it back."""
    modes_mod.set_view(_session_or_die(), 0)
    ui.ok("status line hidden -- `ruti show all` brings it back")


# ------------------------------------------------------------------- defaults


@main.group("defaults", invoke_without_command=True)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def defaults(ctx: click.Context, as_json: bool) -> None:
    """The modes every session starts with. A session's own `ruti mode ...` always wins;
    a changed default also reaches running sessions that never set that mode."""
    if ctx.invoked_subcommand is None:
        _show_defaults(as_json)


@defaults.command("show")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def defaults_show(as_json: bool) -> None:
    """Each mode's default, and whether it is yours or the built-in one."""
    _show_defaults(as_json)


def _show_defaults(as_json: bool) -> None:
    overrides = modes_mod.user_defaults()
    effective = modes_mod.effective_defaults()
    if as_json:
        ui.emit_json({"defaults": effective, "overridden": sorted(overrides)})
        return
    for key, value in effective.items():
        shown = ("on" if value else "off") if isinstance(value, bool) else value
        origin = "[ok]set[/ok]" if key in overrides else "[muted]built-in[/muted]"
        ui.say(f"  {key:<8}: {shown:<5} {origin}")


@defaults.command("set")
@click.argument("pairs", nargs=-1, required=True, metavar="KEY=VALUE...")
def defaults_set(pairs: tuple[str, ...]) -> None:
    """Set defaults, e.g. `ruti defaults set coding=on free=soft wait=on`."""
    values = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise click.ClickException(f"expected KEY=VALUE, got {pair!r}")
        values[key.strip()] = value.strip()
    try:
        written = modes_mod.set_defaults(values)
    except ValueError as exc:
        raise click.ClickException(f"{exc} -- nothing was changed") from exc
    shown = ", ".join(f"{k}={('on' if v else 'off') if isinstance(v, bool) else v}"
                      for k, v in written.items())
    ui.ok(f"defaults set: {shown}")


@defaults.command("clear")
@click.argument("keys", nargs=-1)
def defaults_clear(keys: tuple[str, ...]) -> None:
    """Back to the built-in default for the named modes, or for all of them."""
    try:
        modes_mod.clear_defaults(list(keys) or None)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    ui.ok(f"cleared: {', '.join(keys)}" if keys else "all defaults back to built-in")


# ----------------------------------------------------------------------- timemachine


@main.command("timemachine", context_settings={"ignore_unknown_options": True,
                                               "allow_extra_args": True,
                                               "help_option_names": []})
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def timemachine(args: tuple[str, ...]) -> None:
    """Letters from the project's future: brief | warn | travel | learn | expedition |
    backtest | check | status | vendor [DIR]. `--root DIR` picks the project (default:
    the git checkout around the working directory). The same engine runs vendored in a
    project as `scripts/time-machine/tm.py`; `vendor` refreshes that copy."""
    from . import timemachine as tm_mod

    raise SystemExit(tm_mod.main(["ruti timemachine", *args]))


# ----------------------------------------------------------------------- mode


@main.group("mode", invoke_without_command=True)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.pass_context
def mode(ctx: click.Context, as_json: bool) -> None:
    """Session task modes: `coding` biases delegation toward the coding harness and
    coding-tuned models; `free` keeps it on zero-cost models. Both are scoped to this
    Claude Code session, like `ruti off`."""
    if ctx.invoked_subcommand is not None:
        return

    session_id = sessions.current_session_id()
    state = modes_mod.current(session_id)

    if as_json:
        ui.emit_json({"session": session_id, **state})
        return

    if not session_id:
        ui.warn(f"no ${sessions.ENV_VAR} in the environment -- modes only mean something "
                "run from inside a Claude Code session")
    ui.say(f"  coding : {'[ok]on[/ok]' if state['coding'] else '[muted]off[/muted]'}")
    free = state["free"]
    ui.say(f"  free   : {'[muted]off[/muted]' if free == 'off' else f'[ok]{free}[/ok]'}")
    jev_on = state["jev"] and jev.configured()
    jev_why = "" if state["jev"] else " (switched off for this session)"
    if state["jev"] and not jev.configured():
        jev_why = " (no key)"
    ui.say(f"  jev    : {'[ok]on[/ok]' if jev_on else '[muted]off[/muted]'}{jev_why}")
    council_level = state["council"]
    ui.say(f"  council: {'[muted]off[/muted]' if council_level == 'off' else f'[ok]{council_level}[/ok]'}")
    ui.say(f"  wait   : {'[ok]on[/ok]' if state['wait'] else '[muted]off[/muted]'}")
    ui.say(f"  flow   : {'[ok]on[/ok]' if state['flow'] else '[muted]off[/muted]'}")
    ui.say(f"  manager: {'[ok]on[/ok]' if state['manager'] else '[muted]off[/muted]'}")
    ui.say(f"  timemachine: {'[ok]on[/ok]' if state['timemachine'] else '[muted]off[/muted]'}")
    ui.say(f"  eff+   : {'[ok]on[/ok]' if state['effplus'] else '[muted]off[/muted]'}")
    ui.say(f"  strict : {'[ok]on[/ok]' if state['strict'] else '[muted]off[/muted]'}")
    summary = modes_mod.active_summary(state)
    if summary:
        ui.say(f"\n[muted]active: {summary}[/muted]")


@mode.command("coding")
@click.argument("state", type=click.Choice(["on", "off"]))
def mode_coding(state: str) -> None:
    """Toggle the coding hint. On: the prompt hook tells the manager to prefer the
    registered coding-tuned aliases whenever it delegates, and `route` ranks them up."""
    session_id = _session_or_die()
    modes_mod.set_coding(session_id, state == "on")
    if state == "on":
        ui.ok("coding mode on -- the manager will be told:")
        ui.say(f"  [muted]{ui.literal(modes_mod.coding_note(modes_mod.current(session_id)['free']))}[/muted]")
    else:
        ui.ok("coding mode off")


@mode.command("free")
@click.argument("level", type=click.Choice(["off", "soft", "hard"]))
def mode_free(level: str) -> None:
    """Prefer zero-cost models. `soft` flags and deprioritises paid APIs; `hard`
    makes `route` rule them out and `delegate` refuse them."""
    session_id = _session_or_die()
    modes_mod.set_free(session_id, level)
    ui.ok({
        "off": "free mode off",
        "soft": "free mode: soft -- paid metered APIs are flagged and deprioritised, not blocked",
        "hard": "free mode: hard -- `route` rules out paid metered APIs, `delegate` refuses them",
    }[level])


@mode.command("council")
@click.argument("level", type=click.Choice(["off", "on", "auto"]))
def mode_council(level: str) -> None:
    """Stand a council for judgement calls. `on` asks the manager to convene for
    ambiguous decisions; `auto` lets the classifier decide per question whether one is
    worth the spend. Both add a judge to `ruti council`."""
    session_id = _session_or_die()
    modes_mod.set_council(session_id, level)
    ui.ok({
        "off": "council mode off -- `ruti council` still works when you call it",
        "on": "council mode: on -- the manager is told to convene before ambiguous calls",
        "auto": "council mode: auto -- the classifier decides per question, and refuses "
                "most of them",
    }[level])
    if level != "off" and not jev.configured():
        ui.warn("no classifier key, so there is no judge and `auto` cannot decide -- "
                "councils will still convene when you ask for one")


@mode.command("wait")
@click.argument("state", type=click.Choice(["on", "off", "pause"]))
def mode_wait(state: str) -> None:
    """Ride the five-hour window to its edge instead of off it. At 90% the manager is
    told to assess its open tasks; at 95% tool calls are refused and it writes a
    checkpoint; after the reset the Stop hook resumes the same session by itself.
    `pause` arms that resume early, for a turn the manager wants to end before 95%."""
    from . import wait as wait_mod

    session_id = _session_or_die()
    if state == "pause":
        # The arming is the whole point: a turn that just ends below the pause line
        # leaves the Stop hook nothing to act on, and the session waits for the user.
        clock = wait_mod.pause(session_id, quota.load())
        if clock is None:
            why = ("`ruti mode wait on` first" if not modes_mod.current(session_id).get("wait")
                   else "no current reset time to wait for")
            ui.bad(f"cannot pause this session -- {why}")
            raise SystemExit(1)
        ui.ok(f"paused until the reset at {clock} -- end the turn after writing a "
              "checkpoint; the Stop hook resumes the session then")
        return
    modes_mod.set_wait(session_id, state == "on")
    if state == "off":
        ui.ok("wait mode off -- any pause in progress is released")
        return
    ui.ok(f"wait mode on -- assess at {wait_mod.NOTICE_AT:.0f}%, pause at "
          f"{wait_mod.PAUSE_AT:.0f}%, resume after the reset")
    ui.say("[muted]needs the PreToolUse/PostToolUse/Stop hooks from `ruti install`; while "
           "paused, Esc in Claude Code cancels the wait[/muted]")


@mode.command("flow")
@click.argument("state", type=click.Choice(["on", "off"]))
def mode_flow(state: str) -> None:
    """Hand a long task to a fresh session before this one's context fills. At 50% the
    manager is told to write a handoff; from 60% tools are refused until it does; the
    Stop hook then opens `claude` in a new window, which picks up the handoff and these
    modes. The old window stays open."""
    from . import flow as flow_mod

    session_id = _session_or_die()
    modes_mod.set_flow(session_id, state == "on")
    if state == "off":
        ui.ok("flow mode off -- a handoff not yet launched is dropped, and a session that "
              "handed off is released")
        return
    ui.ok(f"flow mode on -- hand off at {flow_mod.FLOW_AT:.0f}% context, tools refused from "
          f"{flow_mod.FORCE_AT:.0f}% until then, at most {flow_mod.MAX_HOPS} sessions in a chain")
    ui.say("[muted]the new session inherits this one's permission mode; needs the hooks "
           "from `ruti install`[/muted]")
    import os

    # Said now rather than only at handoff time: by then nobody may be watching, and the
    # new window would sit on the trust question until someone is.
    if flow_mod.trusted(os.getcwd()) is False:
        ui.warn(flow_mod.untrusted_note(os.getcwd()))


@mode.command("manager")
@click.argument("state", type=click.Choice(["on", "off"]))
def mode_manager(state: str) -> None:
    """Rank the seat this session is on: model alias x effort, for the task and the
    band. On: the prompt hook says which `/model` and `/effort` to type when the seat
    is wrong for the work, and a flow handoff opens the next session on the right one.
    It cannot switch the model itself -- only the user can."""
    session_id = _session_or_die()
    modes_mod.set_manager(session_id, state == "on")
    if state == "off":
        ui.ok("manager mode off -- no seat advice for this session")
        return
    ui.ok("manager mode on -- when the current seat is wrong for the work, you will be "
          "told which `/model` and `/effort` the user should type")
    ui.say("[muted]the model switch itself is the user's: no hook can change it, and a "
           "switch re-reads the context uncached, so a change of model is asked for at "
           "the next boundary[/muted]")


@mode.command("eff+")
@click.argument("state", type=click.Choice(["on", "off"]))
def mode_effplus(state: str) -> None:
    """Think harder. On: every seat the manager recommends gets one effort level more --
    medium becomes high, high xhigh, xhigh max -- while the window still permits it
    (a seat the band blocks is not bumped). Costs window; `ruti defaults set effplus=on`
    makes it the default."""
    session_id = _session_or_die()
    modes_mod.set_effplus(session_id, state == "on")
    ui.ok("eff+ on -- recommended seats get one effort level more" if state == "on"
          else "eff+ off")


@mode.command("timemachine")
@click.argument("state", type=click.Choice(["on", "off"]))
def mode_timemachine(state: str) -> None:
    """Letters from the project's past. On: a project with docs/future-letters.yaml
    gets a brief at session start (how long since the last session, the letters for
    the work in its queue, ticking bombs) and a letter before each edit of a file
    under one. A project that wires its own hook keeps it; ruti stays silent there."""
    session_id = _session_or_die()
    modes_mod.set_timemachine(session_id, state == "on")
    ui.ok(f"time machine {state} -- see `ruti timemachine status` for this project")


@mode.command("strict")
@click.argument("state", type=click.Choice(["on", "off"]))
@click.option("--session", "session_id", default=None,
              help="Another session's id (an operator turning it on for a worker).")
def mode_strict(state: str, session_id: str | None) -> None:
    """Make `ruti route` binding. On: a code edit is refused while the last ranking's
    delegate has not been used (delegate it, or `ruti decline "<why>"`), and after ~40
    lines of code with no ranking (400 after one). Docs, config and task files do not
    count."""
    session_id = session_id or _session_or_die()
    modes_mod.set_strict(session_id, state == "on")
    ui.ok(f"strict delegation {state} for session {session_id}")


@main.command("decline")
@click.argument("reason")
@click.option("--json", "as_json", is_flag=True)
def decline(reason: str, as_json: bool) -> None:
    """Keep the last ranking's work in this session, saying why. Recorded in the ledger
    and counted apart from ignored rankings in `ruti report`; under strict mode it
    lifts the edit gate until the next ranking."""
    reason = reason.strip()
    if len(reason) < 8:
        ui.warn("say why in a few words -- a reason is what makes a decline different "
               "from ignoring the ranking")
        raise SystemExit(2)
    route = ledger.last_route(ledger.current_session())
    ledger.record("decline", reason=reason,
                  recommended=(route or {}).get("recommended"))
    if as_json:
        ui.emit_json({"declined": True, "reason": reason,
                      "recommended": (route or {}).get("recommended")})
    else:
        ui.ok(f"declined {(route or {}).get('recommended') or 'the last ranking'}: {reason}")


@mode.command("jev")
@click.argument("state", type=click.Choice(["on", "off"]))
def mode_jev(state: str) -> None:
    """Toggle the task classifier. Off: `route --describe` stops calling out, and the
    prompt hook goes back to a generic reminder instead of a guessed command."""
    session_id = _session_or_die()
    modes_mod.set_jev(session_id, state == "on")
    if state == "on" and not jev.configured():
        ui.warn(f"classifier on, but {jev.TRANSPORTS[jev.DEFAULT_TRANSPORT]['key_env']} "
                "is unset, so nothing will be classified")
        return
    ui.ok(f"classifier {state}")


def _free_status_of(alias: str) -> bool | None:
    """True if the alias is a confirmed zero-cost model, False if confirmed paid,
    None if ruti has no record of it either way."""
    for record in providers_mod.load_registry()["providers"]:
        if record["alias"] == alias:
            return record.get("free")
    return None


def _guard_free_mode(model_alias: str, as_json: bool) -> None:
    """Warn, or in `hard` mode refuse, before delegating to a non-free model."""
    level = modes_mod.current(sessions.current_session_id())["free"]
    if level == "off":
        return
    status = _free_status_of(model_alias)
    if status is True:
        return
    detail = "a paid metered API" if status is False else "not a confirmed zero-cost model"
    if level == "hard":
        message = (f"free mode (hard) is on and {model_alias!r} is {detail} -- "
                   "`ruti mode free soft` to allow it, or delegate to a `:free`/`free` alias")
        if as_json:
            ui.emit_json({"blocked": True, "reason": message})
        else:
            ui.bad(message)
        raise SystemExit(1)
    ui.warn(f"free mode is on and {model_alias!r} is {detail} -- proceeding anyway")


def _refuse_if_disabled(as_json: bool) -> None:
    """Exit before doing any work if `ruti off` is in effect for this session."""
    if not sessions.is_disabled(sessions.current_session_id()):
        return
    message = "ruti is OFF for this session -- run `ruti on` to resume, or do this in-session."
    if as_json:
        ui.emit_json({"disabled": True, "message": message})
    else:
        ui.bad(message)
    raise SystemExit(1)


# ----------------------------------------------------------------------- flow


@main.group("flow")
def flow_group() -> None:
    """Flow mode's handoff from one session to the next (see `ruti mode flow`)."""


@flow_group.command("may-close")
@click.option("--session", "session_id", default=None)
@click.option("--wait", "wait_s", default=0.0, type=float,
              help="Seconds to wait for the Stop hook to launch the next session.")
def flow_may_close(session_id: str | None, wait_s: float) -> None:
    """JSON: whether this handed-off session may close itself (the `ruti-seat` mod asks)."""
    import time

    from . import flow as flow_mod

    session_id = session_id or sessions.current_session_id() or ""
    deadline = time.monotonic() + max(0.0, wait_s)
    verdict = flow_mod.may_close(session_id)
    while verdict["why"] == "not handed off" and time.monotonic() < deadline:
        time.sleep(0.5)
        verdict = flow_mod.may_close(session_id)
    ui.emit_json(verdict)


@flow_group.command("active")
@click.option("--session", "session_id", default=None)
def flow_active(session_id: str | None) -> None:
    """JSON: whether flow mode is on for this session (the `ruti-seat` mod asks)."""
    session_id = session_id or sessions.current_session_id() or ""
    ui.emit_json({"flow": bool(modes_mod.current(session_id).get("flow"))})


@flow_group.command("handoff")
@click.option("--file", "file_path", type=click.Path(exists=True, dir_okay=False),
              help="Read the handoff from a file instead of stdin.")
@click.option("--title", default=None,
              help="The session's name; or put `Title: ...` as the first line.")
@click.option("--early", "early", default=None, metavar="REASON",
              help="Hand off although the context is far from full, saying why.")
def flow_handoff(file_path: str | None, title: str | None, early: str | None) -> None:
    """Write this session's handoff -- Title (2-10 words naming the next piece of work),
    Goal, Done, In progress, Next steps, Key files, Decisions, Instructions -- for the next
    session to continue from, named after it."""
    import os
    import sys
    from pathlib import Path

    from . import flow as flow_mod

    session_id = _session_or_die()
    if not modes_mod.current(session_id)["flow"]:
        raise click.ClickException("flow mode is off for this session -- `ruti mode flow on` "
                                   "first")
    if file_path:
        data = Path(file_path).read_bytes()
    elif not sys.stdin.isatty():
        data = click.get_binary_stream("stdin").read()
    else:
        # A terminal rather than a pipe: nothing was sent, and waiting on it would hang a
        # session that only came here to add the title its handoff was refused for.
        data = b""
    # Bytes, decoded here: a heredoc from Git Bash arrives as UTF-8 whatever the console
    # code page says, and reading it as cp1251 would mangle every Cyrillic word in it.
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode(errors="replace")
    if not text.strip() and not file_path:
        # Nothing sent, so this is the second half of a refused handoff: its text is
        # already on disk and only the title was missing.
        text = flow_mod.load_draft(session_id) or ""
    try:
        text = flow_mod.prepare_handoff(text, title)
    except flow_mod.TitleError as exc:
        kept = ""
        if text.strip() and flow_mod.save_draft(session_id, text):
            kept = ('Your text is kept: run `ruti flow handoff --title "<the title>"` -- '
                    'nothing else to send.')
        raise click.ClickException(
            f"the handoff was not written: {exc}.\n{flow_mod.HANDOFF_TITLE_HELP}\n{kept}"
        ) from exc
    early = (early or "").strip() or None
    used = flow_mod.context_watch.used(session_id)
    if not early and used is not None and used < flow_mod.EARLY_AT:
        # Kept like a refused title: if the hand-off really is wanted, nothing is re-sent.
        kept = flow_mod.save_draft(session_id, text)
        raise click.ClickException(
            f"the handoff was not written: the context is only {used:.0f}% used (the status "
            f"line's measure, not your token count) -- below {flow_mod.EARLY_AT:.0f}% a full "
            "context is not a reason. Keep working here, unless all of these hold: nothing "
            "is in progress (work committed, tests green); the next task is large and does "
            "not need this conversation's detail; and carrying this context into it costs "
            "more than a fresh start (every request re-reads it). Then: "
            '`ruti flow handoff --early "<why>"`'
            + (" -- your text is kept, nothing else to send." if kept else ".")
        )
    try:
        path = flow_mod.write_handoff(session_id, text, os.getcwd(), early=early)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    flow_mod.clear_draft(session_id)
    ui.ok(f"handoff written: {path}")
    ui.say("[muted]session name: " + ui.literal(flow_mod.handoff_title(text) or "")
           + " (flow N/5 is added)[/muted]")
    ui.say("[muted]end the turn now -- the Stop hook opens the next session[/muted]")


# ---------------------------------------------------------------------------- route


@main.command()
@click.option("--kind", default="implement",
              type=click.Choice(["boilerplate", "implement", "refactor", "debug",
                                 "analyze", "review", "security"]),
              help="What sort of work this is.")
@click.option("--files", type=int, default=1, help="How many files it touches.")
@click.option("--loc", type=int, default=50, help="Rough lines of code involved.")
@click.option("--needs-tools/--no-tools", default=True,
              help="Whether the executor must write files itself.")
@click.option("--repo-context", type=click.Choice(["none", "small", "large"]), default="small",
              help="How much of the repository has to be in context.")
@click.option("--risk", type=click.Choice(["low", "medium", "high"]), default="low")
@click.option("--latency", type=click.Choice(["interactive", "background"]), default="background")
@click.option("--probe", is_flag=True,
              help="Rank without recording a recommendation: for checking what route "
                   "would say, not for a task about to start. The prompt hook then has "
                   "nothing to remind you to delegate.")
@click.option("--describe", default=None,
              help="A sentence or two about the task. A classifier reads it and derives "
                   "the kind and how much judgement the work needs, instead of taking "
                   "your word for them. It may only make routing more cautious.")
@click.option("--language", default=None,
              help="The project's programming language, for the rankings coding mode "
                   "consults (e.g. TypeScript, Python, C#). Detected from the current "
                   "directory when omitted.")
@click.option("--json", "as_json", is_flag=True)
def route(kind: str, files: int, loc: int, needs_tools: bool, repo_context: str,
          risk: str, latency: str, probe: bool, describe: str | None,
          language: str | None, as_json: bool) -> None:
    """Rank the executors for a task you have already classified."""
    _refuse_if_disabled(as_json)
    language = _language_option(language)
    task = router.Task(kind=kind, files=files, loc=loc, needs_tools=needs_tools,
                       repo_context=repo_context, risk=risk, latency=latency)

    notes: list[str] = []
    guess = None
    if describe and not _classifier_on():
        notes = ["classifier off for this session (`ruti mode jev on` re-enables it)"]
    elif describe:
        guess = jev.classify(describe)
        if guess is not None:
            task, notes = router.apply_classification(task, guess)
        else:
            notes = ["classifier unavailable, so the flags you passed stand unchanged"]

    result = router.rank(task, record=not probe, described=describe, guess=guess,
                         language=language)
    if guess is not None:
        result["classifier"] = guess.summary()
    if notes:
        result["classifier_notes"] = notes

    if as_json:
        ui.emit_json(result)
        return

    q = result["quota"]
    freshness = "" if q["freshness"] == "live" else f" [warn]({q['freshness']})[/warn]"
    used = f"{q['five_hour_used']:.0f}%" if q["five_hour_used"] is not None else "?"
    ui.say(f"[head]{q['band']}[/head]  {used} of the 5h window used{freshness}")
    ui.say(f"[muted]task: {result['task']['kind']}, ~{result['task']['estimated_tokens']} tokens, "
           f"difficulty {result['task']['difficulty']}[/muted]")
    ranked_by = result["rankings"]
    if ranked_by.get("days"):
        how = "detected" if ranked_by["detected"] else "given"
        ui.say(f"[muted]rankings: {ranked_by['language']} ({how}), OpenRouter token share "
               f"over {len(ranked_by['days'])} day(s) to {ranked_by['days'][-1]}[/muted]")
    elif result["modes"].get("coding"):
        ui.say(f"[muted]rankings: not applied -- {ranked_by['unavailable']}[/muted]")

    if notes:
        ui.heading("Classifier")
        for note in notes:
            ui.say(f"  [muted]- {ui.literal(note)}[/muted]")

    ui.heading("Eligible")
    for entry in result["ranked"]:
        ui.say(f"  [ok]{entry['score']:.2f}[/ok]  {entry['executor']}  {_executor_tags(entry)}  "
               f"[muted]{entry['command']}[/muted]")
        for reason in entry["reasons"]:
            ui.say(f"        [muted]- {ui.literal(reason)}[/muted]")

    if result["rejected"]:
        ui.heading("Ruled out")
        for entry in result["rejected"]:
            ui.say(f"  [bad]x[/bad]  {entry['executor']} {_executor_tags(entry)}: "
                   f"{ui.literal(entry['blockers'][0])}")

    ui.heading("Advice")
    ui.say(f"  {ui.literal(result['advice'])}")


def _language_option(language: str | None) -> str | None:
    """`--language` checked against the tags OpenRouter ranks, case and aliases aside.

    An unknown name is refused rather than ignored: silently dropping it would fall
    back to detection and rank for a language the user just said was wrong.
    """
    if language is None:
        return None
    tag = rankings_mod.normalize_language(language)
    if tag is None:
        raise click.BadParameter(
            f"{language!r} is not one OpenRouter ranks; one of: "
            + ", ".join(rankings_mod.LANGUAGES),
            param_hint="--language",
        )
    return tag


def _executor_tags(entry: dict) -> str:
    """`(router: ..., metered: ...)` -- who picks the model, and who gets paid."""
    tags = []
    if entry.get("router"):
        tags.append("[warn]router: picks the model per request[/warn]")
    if entry.get("metered") is True:
        tags.append(f"[warn]metered: {ui.literal(entry['pays_in'])}[/warn]")
    elif entry.get("metered") is None:
        tags.append("[warn]price unknown[/warn]")
    elif entry["tier"] == "remote":
        tags.append("[ok]zero-cost[/ok]")
    elif entry["tier"] == "local":
        tags.append("[ok]local[/ok]")
    else:
        tags.append("[muted]subscription[/muted]")
    return "(" + ", ".join(tags) + ")"


def _classifier_on() -> bool:
    """Whether this session still wants task descriptions classified."""
    return bool(modes_mod.current(sessions.current_session_id()).get("jev", True))


@main.command()
@click.argument("description", nargs=-1, required=True)
@click.option("--transport", type=click.Choice(sorted(jev.TRANSPORTS)),
              default=jev.DEFAULT_TRANSPORT,
              help="Which endpoint answers. Both speak the same wire format.")
@click.option("--json", "as_json", is_flag=True)
def classify(description: tuple[str, ...], transport: str, as_json: bool) -> None:
    """Say what a task looks like, without ranking anyone to do it.

    For checking the classifier against your own read of a task. `ruti route
    --describe` is the same call wired into a ranking.
    """
    _refuse_if_disabled(as_json)
    text = " ".join(description).strip()

    if not _classifier_on():
        message = "the classifier is off for this session; `ruti mode jev on` re-enables it"
        if as_json:
            ui.emit_json({"classified": False, "reason": message})
        else:
            ui.warn(message)
        return

    if not jev.configured(transport):
        message = (f"no key for the {transport} transport "
                   f"({jev.TRANSPORTS[transport]['key_env']} is unset)")
        if as_json:
            ui.emit_json({"classified": False, "reason": message})
        else:
            ui.say(f"[warn]{message}[/warn]")
        return

    guess = jev.classify(text, transport=transport)
    if guess is None:
        if as_json:
            ui.emit_json({"classified": False, "reason": "the classifier did not answer"})
        else:
            ui.say("[warn]the classifier did not answer; routing is unaffected[/warn]")
        return

    if as_json:
        ui.emit_json({"classified": True, **guess.summary()})
        return

    ui.say(f"[head]{guess.kind}[/head]  [muted]confidence {guess.kind_confidence:.2f}[/muted]")
    ui.say(f"  difficulty {guess.difficulty:.2f} "
           f"[muted](confidence {guess.difficulty_confidence:.2f})[/muted]")
    ui.say(f"  trivial: {'yes' if guess.trivial else 'no'} "
           f"[muted]({guess.trivial_probability:.2f})[/muted]")
    ui.say(f"[muted]{guess.model} via {guess.transport}, {guess.latency_ms:.0f} ms, "
           f"${guess.cost_usd:.6f}[/muted]")


# --------------------------------------------------------------------------- manager


@main.command()
@click.option("--kind", default=None,
              type=click.Choice(["boilerplate", "implement", "refactor", "debug",
                                 "analyze", "review", "security"]),
              help="What sort of work the session is about to manage.")
@click.option("--describe", default=None,
              help="A sentence or two about the work. A classifier reads it for the "
                   "kind and the difficulty, unless you passed --kind or --difficulty, "
                   "which are taken on faith.")
@click.option("--difficulty", type=float, default=None,
              help="How much judgement the work demands, 0..1. Omitted, it comes from "
                   "the kind, and from --describe where that is confident enough.")
@click.option("--fable", is_flag=True,
              help="Consider Fable. It is a strong seat, and it bills usage credits "
                   "rather than subscription window, so it is ruled out without this.")
@click.option("--json", "as_json", is_flag=True)
def manager(kind: str | None, describe: str | None, difficulty: float | None,
            fable: bool, as_json: bool) -> None:
    """Rank the seats this session could manage on, and say whether to move off this
    one. A seat is a model alias and an effort: `opus/high`, `haiku`."""
    session_id = sessions.current_session_id()

    notes: list[str] = []
    guess = None
    if describe and not _classifier_on():
        notes = ["classifier off for this session (`ruti mode jev on` re-enables it)"]
    elif describe:
        guess = jev.classify(describe)
        if guess is None:
            notes = ["classifier unavailable, so the flags you passed stand unchanged"]

    difficulty_source = "kind"
    if difficulty is None:
        difficulty_source = "kind"
        if guess is not None and guess.difficulty_confidence >= manager_mod.DIFFICULTY_CONFIDENCE:
            difficulty = guess.difficulty
            difficulty_source = "jev"
    elif guess is not None:
        notes.append(f"difficulty: kept {difficulty:.2f} from --difficulty rather than the "
                     f"guess {guess.difficulty:.2f} ({guess.difficulty_confidence:.2f})")

    # The kind moves a seat between model families and a security block, so it is only
    # taken from the guess where the guess is confident and you asserted nothing.
    if kind is None:
        if guess is not None and guess.kind_confidence >= manager_mod.KIND_CONFIDENCE:
            kind = guess.kind
            notes.append(f"kind: {guess.kind} ({guess.kind_confidence:.2f})")
        else:
            kind = "implement"
            if guess is not None:
                notes.append(f"kind: implement; the guess {guess.kind} "
                             f"({guess.kind_confidence:.2f}) is not confident enough")
    elif guess is not None:
        notes.append(f"kind: kept {kind} from --kind rather than the guess "
                     f"{guess.kind} ({guess.kind_confidence:.2f})")

    result = manager_mod.advise(
        kind=kind, difficulty=difficulty, session_id=session_id, allow_fable=fable,
        difficulty_source=difficulty_source,
    )
    result_json = result.summary()
    if notes:
        result_json["classifier_notes"] = notes

    if as_json:
        ui.emit_json(result_json)
        return

    task = result_json["task"]
    ui.say(f"[head]{result.band}[/head]  {ui.literal(str(quota.BAND_POLICY[result.band]['guidance']))}")
    ui.say(f"[muted]task: {task['kind']}, difficulty {task['difficulty']} "
           f"(needs {task['required']}, {task['source']})[/muted]")
    now = result_json["current"]
    ui.say(f"[muted]now: {now['seat'] if now else 'unknown -- no status-line reading yet'}[/muted]")

    ui.heading("Seats")
    for entry in result_json["ranked"][:8]:
        if entry["eligible"]:
            ui.say(f"  [ok]{entry['score']:.2f}[/ok]  {entry['seat']}  "
                   f"[muted]cap {entry['capability']:.2f}, burn {entry['burn']:.2f}[/muted]")
        else:
            ui.say(f"  [bad]x[/bad]  {entry['seat']}  "
                   f"[muted]{ui.literal(entry['blockers'][0])}[/muted]")

    ui.heading("Advice")
    best = result.best
    if best is None:
        ui.say(f"  [muted]{ui.literal(result.switch['reason'])}[/muted]")
        return
    # What is left to type, not what would be typed from scratch: the same model is
    # already on, so only the effort is asked for. An empty list is the stay verdict,
    # and the reason below says so.
    typed = best.seat.commands(result.current)
    if typed:
        ui.say(f"  Type: [head]{ui.literal('  '.join(typed))}[/head]")
    verdict = result.switch["verdict"]
    if verdict == "stay":
        ui.say(f"  [ok]{ui.literal(result.switch['reason'])}[/ok]")
    elif verdict == "boundary":
        ui.say(f"  [warn]{ui.literal(result.switch['reason'])}[/warn]")
    else:
        ui.say(f"  [muted]{ui.literal(result.switch['reason'])}[/muted]")


@main.command()
@click.option("--model", required=True, help="Proxy model name, e.g. local-qwen3-4b.")
@click.option("--task", default=None, help="The instruction. Use --task-file for anything long.")
@click.option("--task-file", type=click.Path(exists=True), default=None)
@click.option("--dir", "directory", type=click.Path(exists=True), default=".",
              help="Where the work belongs.")
@click.option("--timeout", type=float, default=delegate_mod.DEFAULT_TIMEOUT)
@click.option("--local-only", is_flag=True,
              help="Send model requests directly to LM Studio; refuse remote aliases and fallback.")
@click.option("--worktree", "isolated", is_flag=True,
              help="Run in a detached HEAD checkout; exclude uncommitted source edits and export a patch.")
@click.option("--json", "as_json", is_flag=True)
def delegate(model: str, task: str | None, task_file: str | None, directory: str,
             timeout: float, local_only: bool, isolated: bool, as_json: bool) -> None:
    """Run a task through `opencode` and report back in a few lines."""
    from pathlib import Path

    _refuse_if_disabled(as_json)

    if task_file:
        text = Path(task_file).read_text(encoding="utf-8")
    elif task:
        text = task
    else:
        raise click.ClickException("give either --task or --task-file")

    _guard_free_mode(model.split("/")[-1], as_json)

    qualified = model if "/" in model else f"ruti-router/{model}"
    outcome = delegate_mod.run(
        text, model=qualified, directory=Path(directory).resolve(), timeout=timeout,
        local_only=local_only,
        isolated=isolated,
    )

    if as_json:
        ui.emit_json(outcome.summary())
        raise SystemExit(0 if outcome.ok else 1)

    if outcome.substituted:
        ui.warn(
            f"you asked for {outcome.model_requested} but the proxy answered as "
            f"{outcome.model_answering} -- a backend is down and the fallback took over. "
            "Work you meant to keep on this machine did not stay here."
        )
    if outcome.ok:
        ui.ok(f"{outcome.model_requested} finished in {outcome.duration_s:.0f}s")
    else:
        ui.bad(f"{outcome.model_requested} failed "
               f"({outcome.error or f'exit {outcome.exit_code}'}) after {outcome.duration_s:.0f}s")
    _say_effective_model(outcome)
    if outcome.worktree:
        ui.say("  worktree: " + ui.literal(outcome.worktree["directory"]))
        if outcome.worktree.get("source_dirty_excluded"):
            ui.say("  uncommitted source edits were excluded; the checkout starts at HEAD")
        if outcome.worktree.get("patch"):
            ui.say("  patch: " + ui.literal(outcome.worktree["patch"]))
            ui.say(f"  after review, from the original checkout: ruti worktree apply --run {outcome.run_id}")
    if outcome.files_changed:
        ui.say("  changed: " + ", ".join(outcome.files_changed))
    if outcome.broken_files:
        ui.warn("  the delegate exited cleanly but left Python that does not parse:")
        for entry in outcome.broken_files:
            ui.say(f"    [bad]{ui.literal(entry)}[/bad]")
    if outcome.diff_stat:
        for line in outcome.diff_stat.splitlines():
            ui.say(f"  [muted]{ui.literal(line)}[/muted]")
    if outcome.tail:
        ui.say("[muted]  --- last lines ---[/muted]")
        for line in outcome.tail.splitlines():
            ui.say(f"  [muted]{ui.literal(line)}[/muted]")
    ui.say(f"[muted]  full log: {ui.literal(outcome.log_path)}[/muted]")
    raise SystemExit(0 if outcome.ok else 1)


@main.command()
@click.argument("verdict", type=click.Choice(["ok", "bad"]))
@click.option("--run", "run_id", default=None,
              help="Which delegation, by the `run_id` in its summary. Default: this "
                   "session's latest.")
@click.option("--at", "at", type=float, default=None,
              help="Which delegation, by its ledger `at` timestamp -- for runs logged "
                   "before `run_id` existed. Matched within a second, in any session.")
@click.option("--note", default=None, help="Why, in a few words. Kept in the ledger.")
@click.option("--json", "as_json", is_flag=True)
def verdict(verdict: str, run_id: str | None, at: float | None, note: str | None,
            as_json: bool) -> None:
    """Record the manager's review of a delegation, so the alias's track record counts
    what was actually used.

    Only the manager knows whether a delegate's work was kept: a run killed by its own
    timeout leaves files on disk and reports `ok: false`, and the alias loses ranking for
    work that was used. This is the half of the record only a reader can supply, and
    `track` reads it back.
    """
    if run_id and at is not None:
        raise click.ClickException("pass --run or --at, not both")
    if at is not None:
        run = _delegation_at(at)
        if run is None:
            raise click.ClickException(
                f"no delegation within a second of {at} in the ledger"
            )
    elif run_id:
        run = _delegation_by_id(run_id)
        if run is None:
            raise click.ClickException(
                f"no delegation with run id {ui.literal(run_id)} in the ledger"
            )
    else:
        run = _last_delegation_here()
        if run is None:
            raise click.ClickException(
                "no delegation in this session to give a verdict on -- pass --run"
            )

    model = run.get("model") or "unknown"
    # A run without an id is named by its exact ledger `at`, which `track` matches.
    ref = {"run_id": run["run_id"]} if run.get("run_id") else {"at_ref": run["at"]}
    fields = {**ref, "verdict": verdict, "model": model}
    if note:
        fields["note"] = note
    ledger.record("verdict", **fields)

    if as_json:
        ui.emit_json(fields)
        return
    ui.say(f"verdict {verdict} for {model} run {run.get('run_id') or run['at']}")


def _delegations() -> list[dict]:
    return [e for e in ledger.read_events() if e.get("event") == "delegation"]


def _delegation_by_id(run_id: str) -> dict | None:
    """The delegation with this `run_id`, in any session.

    Scoped to nothing but the id: `--run` exists precisely for the case where the run
    being reviewed is not the last one this session did -- a verdict given hours later
    after reading the diff, or for a run in the session that has since ended.
    """
    for entry in reversed(_delegations()):
        if entry.get("run_id") == run_id:
            return entry
    return None


def _delegation_at(at: float) -> dict | None:
    """The delegation logged nearest to `at`, if one is within a second of it."""
    near = [e for e in _delegations()
            if isinstance(e.get("at"), (int, float)) and abs(e["at"] - at) <= 1.0]
    return min(near, key=lambda e: abs(e["at"] - at), default=None)


def _last_delegation_here() -> dict | None:
    """This session's latest delegation that can be given a verdict on.

    Delegations without a `run_id` are skipped: they predate the field, so a verdict
    could never be matched back to the run it was about.
    """
    session_id = sessions.current_session_id()
    for entry in reversed(_delegations()):
        if entry.get("run_id") and entry.get("session") == session_id:
            return entry
    return None


def _say_effective_model(outcome: delegate_mod.Outcome) -> None:
    """`pareto-code -> anthropic/claude-fable-5-1`, and what it cost if that is known."""
    alias = outcome.model_requested.split("/")[-1]
    spent = outcome.usage
    # ASCII on purpose: through a pipe Python writes the console code page, and on a
    # cp1251 console a real arrow arrives as a literal backslash escape.
    arrow = f"{alias} -> {outcome.model_effective}"
    if outcome.model_effective == usage_mod.UNKNOWN:
        ui.warn(f"  model: {ui.literal(arrow)}"
                + (f" -- {ui.literal(spent.note)}" if spent and spent.note else ""))
        return

    details = []
    if outcome.router:
        details.append("the router's pick")
    if spent and len(spent.models) > 1:
        others = ", ".join(f"{r['model']} x{r['requests']}" for r in spent.models[1:4])
        details.append(f"{spent.models[0]['requests']} of {spent.requests} requests; "
                       f"also {others}")
    elif spent:
        details.append(f"{spent.requests} request{'s' if spent.requests != 1 else ''}")
    if spent and spent.cost_usd is not None:
        details.append(f"${spent.cost_usd:.4f}"
                       + ("" if spent.cost_complete else " for the requests that stated a price"))
    elif spent and spent.requests:
        details.append("cost not stated by the provider")
    ui.say(f"  model: [head]{ui.literal(arrow)}[/head]"
           + (f"  [muted]({ui.literal('; '.join(details))})[/muted]" if details else ""))
    if spent and spent.note:
        ui.say(f"  [muted]{ui.literal(spent.note)}[/muted]")


# --------------------------------------------------------------------------- council


@main.command()
@click.argument("question")
@click.option("--models", default=None,
              help="Comma-separated proxy model names. Default: every enabled remote "
                   "provider. A resident local model can be added explicitly.")
@click.option("--timeout", type=float, default=council_mod.DEFAULT_TIMEOUT)
@click.option("--yes", is_flag=True, help="Skip the cost confirmation.")
@click.option("--auto/--no-auto", default=None,
              help="Ask the classifier first whether the question is worth several "
                   "answers, and decline cheaply if not. Defaults to on when the "
                   "session's council mode is `auto`.")
@click.option("--judge/--no-judge", default=None,
              help="Have the classifier point at the best-argued answer and say "
                   "whether the council agreed. The full answers are printed either "
                   "way. Defaults to on whenever council mode is not off.")
@click.option("--json", "as_json", is_flag=True)
def council(question: str, models: str | None, timeout: float, yes: bool,
            auto: bool | None, judge: bool | None, as_json: bool) -> None:
    """Ask several models the same question and show every answer, unreconciled.

    For a genuinely hard or ambiguous call, not mechanical work -- `ruti route` is
    for that. This spends real money and real context on purpose: N parallel API
    calls, and every raw answer is meant to be read, not just the winning one.
    """
    level = modes_mod.current(sessions.current_session_id())["council"]
    if auto is None:
        auto = level == "auto"
    if judge is None:
        judge = level != "off"

    # The gate runs before the confirmation, not after: its whole purpose is to avoid
    # N paid calls, and asking the user to approve a spend the tool is about to refuse
    # would be a strange order to do it in.
    if auto:
        worth = council_mod.worth_convening(question)
        if worth is None:
            ui.warn("could not judge whether this is worth a council -- deciding that "
                    "is yours, re-run with --no-auto")
            return
        # Logged regardless of the verdict: a refused council still spent the gate's
        # own $0.000025, and the session cost tally would otherwise undercount exactly
        # the calls that saved money by not convening.
        ledger.record("jev_spend", purpose="council_gate", cost_usd=worth.cost_usd)
        if not worth.convene:
            if as_json:
                ui.emit_json({"convened": False, "worth": worth.summary()})
            else:
                ui.say(f"[muted]no council: {ui.literal(worth.reason())}[/muted]")
            return
        if not as_json:
            ui.say(f"[muted]council warranted: {ui.literal(worth.reason())}[/muted]")

    picked = [m.strip() for m in models.split(",")] if models else council_mod.default_models()
    if not picked:
        raise click.ClickException(
            "no remote provider is registered -- `ruti provider add` one first, "
            "or pass --models explicitly"
        )

    if not as_json and not yes:
        ui.warn(f"about to ask {len(picked)} model(s) in parallel: {', '.join(picked)}")
        ui.say("[muted]each is a separate paid API call outside your Claude "
               "subscription; none of this touches the 5h window[/muted]")
        if not click.confirm("Proceed?", default=True):
            ui.say("[muted]nothing sent[/muted]")
            return

    result = council_mod.convene(question, picked, timeout=timeout)
    verdict = council_mod.judge(result) if judge else None
    if verdict is not None:
        ledger.record("jev_spend", purpose="council_judge", cost_usd=verdict.cost_usd)

    if as_json:
        payload = result.summary()
        if verdict is not None:
            payload["verdict"] = verdict.summary()
        ui.emit_json(payload)
        return

    for opinion in result.opinions:
        ui.heading(f"{opinion.model}  [muted]({opinion.duration_s:.1f}s)[/muted]")
        if opinion.ok:
            ui.say(ui.literal(opinion.text))
        else:
            ui.bad(ui.literal(opinion.error))
    failed = sum(1 for o in result.opinions if not o.ok)
    if failed:
        ui.say("")
        ui.warn(f"{failed} of {len(result.opinions)} model(s) did not answer")

    if verdict is not None:
        ui.heading("Judge")
        if verdict.usable:
            ui.say(f"  best argued: [ok]{verdict.best}[/ok] "
                   f"[muted](confidence {verdict.confidence:.2f})[/muted]")
        else:
            ui.say(f"  [muted]no clear winner (confidence {verdict.confidence:.2f})[/muted]")
        ui.say(f"  the council {'agrees' if verdict.agreed else 'is split'} "
               f"[muted]({verdict.agreement:.2f})[/muted]")
        # Said every time, because a pointer from a small fast model is easy to start
        # treating as a verdict once it has been right a few times running.
        ui.say("  [muted]a pointer, not a conclusion: it ranks how well each answer "
               "argues its case, not whether it is right[/muted]")


# ------------------------------------------------------------------------- provider


@main.group()
def provider() -> None:
    """Add and check remote API providers."""


def _pick_provider() -> str:
    ui.say("\n[head]Which provider?[/head]")
    for number, (name, blurb) in enumerate(providers_mod.FEATURED, start=1):
        ui.say(f"  [ok]{number:>2}[/ok]  {name:<14} [muted]{blurb}[/muted]")
    ui.say(f"  [ok]{len(providers_mod.FEATURED) + 1:>2}[/ok]  other        "
           "[muted]anything else litellm supports, or a custom endpoint[/muted]")

    choice = click.prompt("Number", type=int)
    if 1 <= choice <= len(providers_mod.FEATURED):
        return providers_mod.FEATURED[choice - 1][0]

    known = providers_mod.known_providers()
    ui.say(f"[muted]{len(known)} providers are available; type part of a name to filter[/muted]")
    while True:
        needle = click.prompt("Provider name").strip().lower()
        matches = [name for name in known if needle in name]
        if not matches:
            ui.warn("no match")
            continue
        if len(matches) == 1:
            return matches[0]
        ui.say("  " + ", ".join(matches[:25]))


def _unverified(message: str) -> None:
    ui.say(f"[warn]??[/warn]  {message}")


def _report(verdict: providers_mod.Verdict) -> None:
    for stage in verdict.stages:
        mark = {"pass": ui.ok, "fail": ui.bad, "skip": ui.say,
                providers_mod.UNVERIFIED: _unverified}[stage.result]
        timing = f" [muted]({stage.latency_ms} ms)[/muted]" if stage.latency_ms else ""
        prefix = "    " if stage.result == "skip" else ""
        mark(f"{prefix}{stage.name:<10} {ui.literal(stage.detail)}{timing}")


def _serve_written_aliases(no_restart: bool) -> None:
    """Restart the proxy so it serves what was just written, and say what it serves.

    This used to end with advice to restart it by hand with `Stop-ScheduledTask` /
    `Start-ScheduledTask`, which does not work: stopping the task ends only its
    launcher, the proxy it started keeps :4000, and every new alias stays "registered
    but not served" (found live, 2026-09-18). The restart here is the one `ruti doctor
    --fix` does, which kills the listener itself and confirms the port is free.
    """
    if no_restart:
        # Not just "the new aliases": the same message is read after a removal, where
        # what has to stop being served is the point.
        ui.say("[muted]the running proxy was left alone (--no-restart) -- it serves what the "
               "config now declares once `ruti doctor --fix` restarts it[/muted]")
        return
    ui.heading("Restarting the proxy")
    try:
        ui.ok(doctor_mod._fix_proxy_restart())
    except Exception as exc:
        ui.bad(f"restart failed: {ui.literal(str(exc))}")
        ui.say("[muted]registered, but not served until the proxy restarts -- `ruti doctor` "
               "says what is in the way, `ruti doctor --fix` retries[/muted]")
        return
    declared = litellm_cfg.declared_models()
    served = set(litellm_cfg.served_models())
    missing = [name for name in declared if name not in served]
    count = f"{len(declared) - len(missing)} of {len(declared)}"
    if missing:
        ui.warn(f"proxy is up, but serving {count} declared model(s) -- not served: "
                f"{', '.join(missing)}; see litellm/litellm.log")
    else:
        ui.ok(f"proxy serving {count} declared model(s)")


@provider.command("add")
@click.option("--provider", "provider_name", default=None, help="Skip the picker.")
@click.option("--model", default=None, help="Model id to register.")
@click.option("--alias", default=None, help="Name to route to through the proxy.")
@click.option("--api-base", default=None, help="Override the endpoint (custom deployments).")
@click.option("--key-stdin", is_flag=True, help="Read the key from stdin instead of prompting.")
@click.option("--no-restart", is_flag=True,
              help="Leave the running proxy alone. By default it is restarted to serve the "
                   "new alias, which fails any delegation running through it right then.")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation before writing.")
def provider_add(provider_name: str | None, model: str | None, alias: str | None,
                 api_base: str | None, key_stdin: bool, no_restart: bool, yes: bool) -> None:
    """Add a provider. Nothing is written unless the key proves itself first."""
    import sys

    name = provider_name or _pick_provider()
    expected = providers_mod.env_var_for(name)

    # An existing environment variable is worth offering rather than making the user
    # dig the key out again -- but it is also worth saying out loud that a plaintext
    # user variable is readable by every process on the machine.
    import os

    key = ""
    if key_stdin:
        key = sys.stdin.read().strip()
    elif os.environ.get(expected):
        ui.say(f"\n[warn]{expected}[/warn] is already set in your environment "
               f"({ui.mask(os.environ[expected])})")
        ui.say("[muted]note: environment variables are readable by every process you run[/muted]")
        if click.confirm("Use it?", default=True):
            key = os.environ[expected]

    while not key:
        key = click.prompt("API key", hide_input=True).strip()
        if len(key) < 12:
            ui.warn("that looks too short to be a key -- did the paste get truncated?")
            key = ""

    if not model:
        model = click.prompt("Model id (e.g. gemini-2.5-flash)").strip()
    qualified = model if "/" in model else f"{name}/{model}"
    alias = alias or click.prompt("Route it through the proxy as", default=model.split("/")[-1])

    ui.heading(f"Testing {qualified}")
    verdict = providers_mod.test_key(name, qualified, key, api_base=api_base)
    _report(verdict)

    if not verdict.usable:
        failure = verdict.failure
        raise click.ClickException(
            f"not saved -- {failure.detail if failure else 'the key did not pass'}"
        )
    if verdict.supports_tools is None:
        ui.warn("tool calling could not be verified; it is registered without it until "
                f"`ruti provider test {alias}` gets an answer")
    elif not verdict.supports_tools:
        ui.warn("this model cannot drive `opencode`; it will be registered for text only")

    index = providers_mod.next_key_index(name)
    env_var = providers_mod.ruti_env_var(name, index)

    ui.heading("About to write")
    ui.say(f"  litellm/.env                    {env_var}=<your key>")
    ui.say(f"  litellm/providers.generated.yaml  {alias} -> {qualified}")
    ui.say(f"  ruti providers.json             registry entry {name}#{index}")
    if not yes and not click.confirm("Write these?", default=True):
        ui.say("[muted]nothing written[/muted]")
        return

    doctor_mod._set_env_var(env_var, key)
    registry = providers_mod.load_registry()
    registry["providers"].append(
        {
            "provider": name,
            "alias": alias,
            "model": qualified,
            "env_var": env_var,
            "api_base": api_base,
            "supports_tools": verdict.supports_tools,
            "enabled": True,
            "verified_at": __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime()),
        }
    )
    providers_mod.save_registry(registry)
    litellm_cfg.write_providers(providers_mod.litellm_entries(registry))
    litellm_cfg.wire_include()

    # Declare it to OpenCode as well. A model the proxy serves but OpenCode has never
    # heard of fails with an opaque "Unexpected server error" that says nothing about
    # the actual cause. From disk, not the proxy: until it restarts it still serves the
    # old list, and handing that over would bring back aliases removed since.
    aliases = sorted(set(litellm_cfg.declared_models()) | {alias})
    litellm_cfg.sync_opencode(aliases)

    ui.ok(f"{alias} registered in LiteLLM and OpenCode")
    _serve_written_aliases(no_restart)


@provider.command("list")
@click.option("--json", "as_json", is_flag=True)
def provider_list(as_json: bool) -> None:
    """Show registered providers."""
    registry = providers_mod.load_registry()
    env = load_dotenv()

    if as_json:
        ui.emit_json(registry)
        return
    if not registry["providers"]:
        ui.say("[muted]no providers registered; add one with `ruti provider add`[/muted]")
        return

    grid = ui.table("ALIAS", "MODEL", "TOOLS", "BILLING", "KEY", "VERIFIED")
    for record in registry["providers"]:
        secret = env.get(record["env_var"], "")
        grid.add_row(
            record["alias"],
            record["model"] + ("\n[warn]router: picks the model per request[/warn]"
                               if openrouter_mod.is_router_record(record) else ""),
            ("[warn]unverified[/warn]" if record.get("supports_tools") is None
             else "[ok]yes[/ok]" if record["supports_tools"] else "[bad]no[/bad]"),
            _billing_label(record.get("free")),
            f"{record['env_var']} = {ui.mask(secret)}" if secret else "[bad]MISSING[/bad]",
            record.get("verified_at", "?"),
        )
    ui.console.print(grid)


def _billing_label(free: bool | None) -> str:
    if free is True:
        return "[ok]zero-cost[/ok]"
    if free is False:
        return "[warn]metered, USD[/warn]"
    return "[muted]unknown[/muted]"


@provider.command("test")
@click.argument("alias", required=False)
@click.option("--json", "as_json", is_flag=True)
def provider_test(alias: str | None, as_json: bool) -> None:
    """Re-run the key checks for one or all registered providers."""
    registry = providers_mod.load_registry()
    env = load_dotenv()
    targets = [r for r in registry["providers"] if alias is None or r["alias"] == alias]
    if not targets:
        raise click.ClickException(f"no provider registered as {alias!r}")

    results = []
    changed = False
    for record in targets:
        key = env.get(record["env_var"], "")
        if not key:
            ui.bad(f"{record['alias']}: {record['env_var']} is missing from .env")
            results.append({"alias": record["alias"], "usable": False, "reason": "key missing"})
            continue
        ui.heading(f"{record['alias']} -> {record['model']}")
        verdict = providers_mod.test_key(
            record["provider"], record["model"], key, api_base=record.get("api_base")
        )
        if not as_json:
            _report(verdict)
        # A conclusive answer replaces what registration recorded -- which may have been
        # "unverified" because the probe then was rate limited. Only a tools stage that
        # ran and was judged counts: when the chat stage or TLS failed first, the probe
        # never ran and `supports_tools` is just the default, not an answer.
        judged = any(s.name == "tools" and s.result in (providers_mod.PASS, providers_mod.FAIL)
                     for s in verdict.stages)
        if judged and record.get("supports_tools") != verdict.supports_tools:
            record["supports_tools"] = verdict.supports_tools
            changed = True
        results.append({
            "alias": record["alias"], "usable": verdict.usable,
            "supports_tools": verdict.supports_tools,
            "stages": [{"name": s.name, "result": s.result, "detail": s.detail}
                       for s in verdict.stages],
        })

    if changed:
        providers_mod.save_registry(registry)
    if as_json:
        ui.emit_json(results)
    raise SystemExit(0 if all(r["usable"] for r in results) else 1)


@provider.command("remove")
@click.argument("alias")
@click.option("--no-restart", is_flag=True,
              help="Leave the running proxy alone. By default it is restarted so it stops "
                   "serving the removed alias, which fails any delegation running through it "
                   "right then.")
@click.option("--yes", is_flag=True)
def provider_remove(alias: str, no_restart: bool, yes: bool) -> None:
    """Remove a provider. The key stays in .env unless you say otherwise."""
    registry = providers_mod.load_registry()
    keep = [r for r in registry["providers"] if r["alias"] != alias]
    removed = [r for r in registry["providers"] if r["alias"] == alias]
    if not removed:
        raise click.ClickException(f"no provider registered as {alias!r}")

    if not yes and not click.confirm(f"Remove {len(removed)} entry/entries for {alias!r}?",
                                     default=False):
        return
    registry["providers"] = keep
    providers_mod.save_registry(registry)
    litellm_cfg.write_providers(providers_mod.litellm_entries(registry))
    # Otherwise OpenCode keeps offering the alias, and a delegation to it fails with the
    # proxy's opaque error instead of never being attempted.
    litellm_cfg.sync_opencode(litellm_cfg.declared_models())
    ui.ok(f"removed {alias}")
    # Keys are shared -- every OpenRouter alias reads RUTI_OPENROUTER_KEY_1 -- so telling
    # the reader to delete the line would take a key the aliases they kept still need
    # away from them. Only a variable nothing keeps is the removed entry's own.
    users = {r["env_var"]: [k["alias"] for k in keep if k.get("env_var") == r["env_var"]]
             for r in removed if r.get("env_var")}
    unused = [var for var, names in users.items() if not names]
    if unused:
        ui.say("[muted]its key is still in litellm/.env -- delete the "
               f"{', '.join(unused)} line(s) if you want it gone[/muted]")
    else:
        sharing = [name for names in users.values() for name in names]
        shown = ", ".join(sharing[:3]) + (", ..." if len(sharing) > 3 else "")
        ui.say(f"[muted]its key stays in litellm/.env: {shown} "
               f"{'still use' if len(sharing) != 1 else 'still uses'} it[/muted]")
    # Without this the process keeps serving the alias the config no longer declares, and
    # a delegation to it is still accepted -- the state `doctor` alone used to call OK.
    _serve_written_aliases(no_restart)


# ----------------------------------------------------------------------- openrouter


@main.group()
def openrouter() -> None:
    """OpenRouter's coding routers and free models: list them, register them."""


@openrouter.command("models")
@click.option("--free/--all", "free_only", default=True,
              help="Only zero-cost models (the default).")
@click.option("--coding/--any", "coding_only", default=True,
              help="Only tool-capable models, which OpenCode requires (the default).")
@click.option("--refresh", is_flag=True, help="Bypass the 6-hour catalogue cache.")
@click.option("--json", "as_json", is_flag=True)
def openrouter_models(free_only: bool, coding_only: bool, refresh: bool, as_json: bool) -> None:
    """The recommended coding models: ruti's shortlist, plus the live catalogue."""
    catalog = openrouter_mod.fetch_catalog(force=refresh)
    rows = openrouter_mod.recommended(catalog, free_only=free_only, coding_only=coding_only)
    registered = {r["alias"] for r in providers_mod.load_registry()["providers"]}
    for row in rows:
        row["registered"] = row["alias"] in registered

    if as_json:
        ui.emit_json({"catalogue_reachable": bool(catalog), "count": len(rows), "models": rows})
        return

    if not catalog:
        ui.warn("OpenRouter's catalogue is unreachable and nothing is cached -- "
                "showing the shortlist, unverified")
    grid = ui.table("SLUG", "ALIAS", "KIND", "CTX", "TOOLS", "COST", "UPSTREAM", "REGISTERED")
    for row in rows:
        grid.add_row(
            row["id"],
            row["alias"],
            # A router's model -- and so its class and its price -- is chosen per
            # request. Saying "paid" alone would hide that the price is open-ended.
            ("[warn]router[/warn]" if row["router"] else "model")
            + (", [ok]code[/ok]" if row["coding"] else ""),
            f"{row['context_length'] // 1000}k" if row["context_length"] else "?",
            "[ok]yes[/ok]" if row["supports_tools"] else "[bad]no[/bad]",
            ("[ok]free[/ok]" if row["free"] else
             "[warn]metered, varies by pick[/warn]" if row["router"] else "metered"),
            "[ok]listed[/ok]" if row["present"] else "[bad]missing[/bad]",
            "[ok]yes[/ok]" if row["registered"] else "[muted]no[/muted]",
        )
    ui.console.print(grid)
    if any(row["router"] for row in rows):
        ui.say("[muted]a router picks the real model per request; `ruti delegate` reports "
               "which one it picked[/muted]")
    ui.say("[muted]register a set with `ruti openrouter setup`[/muted]")


@openrouter.command("suggest")
@click.option("--language", default=None,
              help="Which language's ranking to read (e.g. TypeScript). Detected from "
                   "the current directory when omitted.")
@click.option("--limit", type=int, default=5, show_default=True,
              help="How many unregistered models to list at most.")
@click.option("--refresh", is_flag=True, help="Bypass the 12-hour rankings cache.")
@click.option("--json", "as_json", is_flag=True)
def openrouter_suggest(language: str | None, limit: int, refresh: bool, as_json: bool) -> None:
    """What programmers use most for this project's language, that ruti does not have.

    Reads OpenRouter's per-language token ranking (the last few days), drops what is
    already registered and what cannot drive `opencode` (no tool calling, a window
    under 32k), and prices the rest. Nothing is registered: that stays
    `ruti openrouter setup --models <slug>`, and it is the user's call.
    """
    tag = _language_option(language)
    detected = tag is None
    if detected:
        tag = rankings_mod.detect_language(os.getcwd())
    if tag is None:
        ui.bad("could not tell this project's language -- pass --language "
                "(one of: " + ", ".join(rankings_mod.LANGUAGES) + ")")
        raise SystemExit(1)

    if refresh:
        rankings_mod.fetch_days(tag, force=True)
    catalog = openrouter_mod.fetch_catalog()
    ranking = rankings_mod.load(tag, catalog=catalog)
    free_level = modes_mod.current(sessions.current_session_id())["free"]
    records = [r for r in providers_mod.load_registry()["providers"]
               if r.get("enabled", True) and r.get("model")]
    rows = (rankings_mod.suggestions(ranking, catalog, [r["model"] for r in records],
                                     free_level=free_level, limit=limit)
            if ranking is not None else [])
    # Where what is already registered stands, so a suggestion reads against it.
    have = []
    for record in records:
        share = ranking.share_of(record["model"]) if ranking is not None else None
        if share is not None:
            have.append({"alias": record["alias"], "slug": share.slug,
                         "percent": round(share.percent, 2), "rank": share.rank})
    have.sort(key=lambda entry: entry["rank"])

    if as_json:
        ui.emit_json({
            "language": tag, "detected": detected, "free_mode": free_level,
            "available": ranking is not None,
            "days": ranking.days if ranking is not None else [],
            "registered": have, "suggestions": rows,
        })
        return

    how = "detected" if detected else "given"
    if ranking is None:
        ui.warn(f"OpenRouter's {tag} ranking is unreachable and nothing is cached")
        raise SystemExit(1)
    ui.say(f"[head]{tag}[/head] [muted]({how}) -- share of OpenRouter tokens, "
           f"{ranking.days[0]} to {ranking.days[-1]}[/muted]")
    if have:
        ui.say("registered: " + ", ".join(
            f"{entry['alias']} {entry['percent']:.1f}% (#{entry['rank']})" for entry in have))
    else:
        ui.say("[muted]registered: none of them is in the ranking[/muted]")
    if not rows:
        ui.say("[ok]nothing ranked above what is registered clears the bar[/ok]"
               + (" [muted](free mode is hard: paid models are not listed)[/muted]"
                  if free_level == "hard" else ""))
        return

    grid = ui.table("#", "SHARE", "SLUG", "COST ($/M in/out)", "CTX", "NOTE")
    for row in rows:
        cost = ("[ok]free[/ok]" if row["free"] else
                f"{row['price_in']:g} / {row['price_out']:g}"
                if row["price_in"] is not None and row["price_out"] is not None
                else "metered")
        notes = []
        if row["needs_warning"]:
            notes.append("[warn]paid: free mode is soft[/warn]")
        if row["stealth"]:
            notes.append("[warn]stealth: prompts may be logged[/warn]")
        grid.add_row(str(row["rank"]), f"{row['percent']:.1f}%", row["slug"], cost,
                     f"{row['context_length'] // 1000}k", ", ".join(notes))
    ui.console.print(grid)
    ui.say("[muted]nothing is registered by this -- `ruti openrouter setup --models "
           "<slug>` adds one, once the user agrees[/muted]")


@openrouter.command("setup")
@click.option("--models", "slugs_csv", default=None,
              help="Comma-separated slugs to register. Default: the shortlist, "
                   "confirmed against the catalogue.")
@click.option("--key-stdin", is_flag=True, help="Read the OpenRouter key from stdin.")
@click.option("--skip-verify", is_flag=True,
              help="Register without probing the key first (for when the proxy or "
                   "network is down).")
@click.option("--coding", is_flag=True,
              help="Mark every model selected in this run as tuned for code, so coding "
                   "mode ranks it up. The ones ruti knows as coding models are marked "
                   "regardless.")
@click.option("--no-restart", is_flag=True,
              help="Leave the running proxy alone. By default it is restarted to serve the "
                   "new aliases, which fails any delegation running through it right then.")
@click.option("--yes", is_flag=True, help="Take the defaults and do not ask before writing.")
def openrouter_setup(slugs_csv: str | None, key_stdin: bool, skip_verify: bool,
                     coding: bool, no_restart: bool, yes: bool) -> None:
    """Register the OpenRouter coding shortlist and the free router as routable aliases.

    This is the 'coding harness' switch on the plumbing side: afterwards the `free`
    router and the shortlisted coding models are selectable through the proxy and
    OpenCode, and the proxy is restarted to serve them. Turn the per-session hint on
    separately with `ruti mode coding on`.
    """
    import os
    import sys
    import time

    provider_name = "openrouter"
    expected = providers_mod.env_var_for(provider_name)
    registry = providers_mod.load_registry()
    existing = [r for r in registry["providers"] if r["provider"] == provider_name]
    env = load_dotenv()

    # A key already on file for OpenRouter is reused rather than asked for again.
    reuse_env_var = next(
        (r["env_var"] for r in existing if env.get(r.get("env_var", ""))), None
    )
    key = ""
    if key_stdin:
        key = sys.stdin.read().strip()
    elif reuse_env_var:
        ui.say(f"[muted]reusing the OpenRouter key already in .env ({reuse_env_var})[/muted]")
    elif os.environ.get(expected):
        ui.say(f"\n[warn]{expected}[/warn] is set in your environment "
               f"({ui.mask(os.environ[expected])})")
        if click.confirm("Use it?", default=True):
            key = os.environ[expected]
    while not key and not reuse_env_var:
        key = click.prompt("OpenRouter API key", hide_input=True).strip()
        if len(key) < 12:
            ui.warn("that looks too short to be a key -- did the paste get truncated?")
            key = ""

    catalog = openrouter_mod.fetch_catalog()
    if slugs_csv:
        slugs = [s.strip() for s in slugs_csv.split(",") if s.strip()]
    else:
        slugs = []
        for row in openrouter_mod.recommended(catalog, free_only=True, coding_only=True):
            if not row["shortlisted"]:
                continue
            if not row["present"]:
                ui.say(f"[muted]skipping {row['id']} -- not in the catalogue right now[/muted]")
                continue
            if yes or click.confirm(f"register {row['id']}  ({row['alias']})?", default=True):
                slugs.append(row["id"])
    if not slugs:
        raise click.ClickException("nothing selected")

    # Probe the key once, against a slug certain to exist.
    if not skip_verify:
        probe = openrouter_mod.PARETO_CODE if openrouter_mod.PARETO_CODE in slugs else slugs[0]
        key_to_test = key or env.get(reuse_env_var or "", "")
        ui.heading(f"Testing the key against {probe}")
        verdict = providers_mod.test_key(
            provider_name, openrouter_mod.litellm_model_for(probe), key_to_test
        )
        _report(verdict)
        if not verdict.usable:
            failure = verdict.failure
            raise click.ClickException(
                f"not saved -- {failure.detail if failure else 'the key did not pass'}"
            )

    if reuse_env_var:
        env_var = reuse_env_var
    else:
        index = providers_mod.next_key_index(provider_name)
        env_var = providers_mod.ruti_env_var(provider_name, index)

    by_id = {e.get("id"): e for e in catalog}
    known_aliases = {r["alias"] for r in registry["providers"]}
    planned = []
    marked = []  # already registered, now flagged as coding by --coding
    for slug in slugs:
        alias = openrouter_mod.alias_for(slug)
        if alias in known_aliases:
            if coding:
                marked.extend(r for r in registry["providers"]
                              if r["alias"] == alias and not r.get("coding"))
            ui.say(f"[muted]{alias} already registered -- skipping[/muted]")
            continue
        known_aliases.add(alias)
        planned.append({
            "provider": provider_name,
            "alias": alias,
            "model": openrouter_mod.litellm_model_for(slug),
            "env_var": env_var,
            "api_base": None,
            "supports_tools": True,
            "free": openrouter_mod.is_free(slug, by_id.get(slug)),
            "coding": coding or openrouter_mod.is_coding(slug),
            "router": openrouter_mod.is_router(slug),
            "context_window": openrouter_mod._context(by_id.get(slug)) or None,
            "enabled": True,
            "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
    if not planned and not marked:
        ui.ok("everything selected was already registered")
        _suggest_coding_mode()
        return

    ui.heading("About to write")
    for record in planned:
        ui.say(f"  {record['alias']:<18} -> {record['model']}"
               + ("  [ok](free)[/ok]" if record["free"] else "  [muted](metered)[/muted]")
               + ("  [ok](coding)[/ok]" if record["coding"] else "")
               + ("  [warn](router: picks the model per request)[/warn]"
                  if record["router"] else ""))
    for record in marked:
        ui.say(f"  {record['alias']:<18} already registered, marked as coding")
    if planned and not reuse_env_var:
        ui.say(f"  litellm/.env        {env_var}=<your key>")
    if not yes and not click.confirm("Write these?", default=True):
        ui.say("[muted]nothing written[/muted]")
        return

    for record in marked:
        record["coding"] = True
    if not planned:
        # Only flags changed: nothing the proxy or OpenCode reads, so no restart.
        providers_mod.save_registry(registry)
        ui.ok(f"marked {len(marked)} alias(es) as coding")
        _suggest_coding_mode()
        return

    if not reuse_env_var:
        doctor_mod._set_env_var(env_var, key)
    registry["providers"].extend(planned)
    providers_mod.save_registry(registry)
    litellm_cfg.write_providers(providers_mod.litellm_entries(registry))
    litellm_cfg.wire_include()
    # From disk, not the proxy -- see `provider add`.
    aliases = sorted(set(litellm_cfg.declared_models()) | {r["alias"] for r in planned})
    litellm_cfg.sync_opencode(aliases)

    ui.ok(f"registered {len(planned)} alias(es): {', '.join(r['alias'] for r in planned)}")
    _serve_written_aliases(no_restart)
    _suggest_coding_mode()


def _suggest_coding_mode() -> None:
    """Point at `ruti mode coding on` -- only when it would change something: a coding
    alias is registered for it to prefer, and the mode is not on already."""
    if modes_mod.current(sessions.current_session_id())["coding"]:
        return
    if not modes_mod.coding_aliases():
        return
    ui.say("[muted]turn the hint on with `ruti mode coding on` to have delegation prefer "
           "the coding aliases[/muted]")


@main.command()
@click.option("--fix", is_flag=True, help="Apply the automatic fixes for what is broken.")
@click.option("--json", "as_json", is_flag=True)
def doctor(fix: bool, as_json: bool) -> None:
    """Check for the failures that would otherwise stay silent."""
    report = doctor_mod.run_checks()

    if fix:
        for check in report.fixable:
            ui.say(f"[warn]fixing[/warn] {check.name}: {check.fix_label}")
            try:
                ui.ok("  " + check.fix())
            except Exception as exc:
                ui.bad(f"  fix failed: {type(exc).__name__}: {exc}")
        report = doctor_mod.run_checks()

    # Written from here too, not only from the session-start hook: a problem fixed by
    # hand should stop being shown on the status line now rather than at the next
    # session. Kept unconditionally -- a stale warning kept, a fixed one cleared.
    try:
        report.cache()
    except Exception:
        pass

    if as_json:
        ui.emit_json(
            {
                "status": report.worst,
                "checks": [
                    {"name": c.name, "status": c.status, "message": c.message,
                     "detail": c.detail, "fixable": bool(c.fix and c.status != "ok")}
                    for c in report.checks
                ],
            }
        )
        raise SystemExit(0 if report.worst != "bad" else 1)

    icon = {"ok": ui.ok, "warn": ui.warn, "bad": ui.bad}
    for check in report.checks:
        icon[check.status](f"{check.name:<12} {ui.literal(check.message)}")
        if check.detail:
            ui.say(f"      [muted]{ui.literal(check.detail)}[/muted]")

    remaining = report.fixable
    if remaining and not fix:
        ui.say("")
        ui.say(f"[muted]{len(remaining)} of these can be fixed automatically: run `ruti doctor --fix`[/muted]")
    raise SystemExit(0 if report.worst != "bad" else 1)


@model.command("unload")
@click.argument("identifier", required=False)
@click.option("--all", "unload_all", is_flag=True, help="Unload every loaded model.")
def model_unload(identifier: str | None, unload_all: bool) -> None:
    """Unload a model by IDENTIFIER."""
    loaded = lmstudio.loaded_models()
    if not loaded:
        ui.say("[muted]nothing is loaded[/muted]")
        return

    targets = [m.identifier for m in loaded] if unload_all else [identifier]
    if not unload_all and not identifier:
        raise click.ClickException(
            "name an identifier or pass --all. Loaded: "
            + ", ".join(m.identifier or "?" for m in loaded)
        )

    with file_lock("model-swap", timeout=180.0):
        for target in targets:
            if target:
                lmstudio.unload(target)
                ui.ok(f"unloaded {target}")


if __name__ == "__main__":
    main()
