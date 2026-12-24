"""Hermetic tests for wp-4y0.48 PR2b B4 — Pulse auto-resume wake bootstrap integration.

Covers the thin production hook in ``server._wake_pulse_auto_resume_thread``
(message composition only) and the ``thread_rotation.inject_pulse_resume_bootstrap_context``
adapter:

1. Exact payload/count parity: the enqueued item dict (child_id, parent_id,
   turn_seq, finished_at, sender, status), the single ``_enqueue_parent_callback``
   call with ``attempt_drain=True``, the dict->bool wake mapping and the
   ``run_boot_auto_resume`` wake count are unchanged from pre-B4.
2. Trusted binding: the canonical block is built from the trusted persisted
   manifest entry's thread/role/project cross-checked against the actual
   resolved session identity; ``cwd`` comes strictly from the resolved row.
   No cwd/project guessing, and a bound wake never rides another thread's or
   project's decisions.
3. Invalid bindings (degenerate legacy entry, stale, ambiguous, mismatched,
   probe failure) safely omit the structured context -- the message stays
   byte-identical to the pre-B4 ordinary wake -- with bounded diagnostics and
   a capped, content-free run-log event. Ordinary opt-outs stay silent.
4. Exactly one shared wp-4y0.46 reminder on every path; the header, reason and
   interrupted-run text are preserved untouched; B1 marker-proof idempotence.

Safety rails: mirrors ``tests/test_pulse_autoresume_retro.py``'s hermetic patch
set -- temp dirs, the ``tests/_isolation.py`` sandbox, no HTTP server, no real
restart, no live ``~/.claude`` or ``~/.wolfepack`` state, no paid models.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import (  # noqa: E402
    install_test_sandbox,
    reset_server_caches,
)

install_test_sandbox()

import bootstrap_contract as _bc  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import prompt_reminders  # noqa: E402
import providers as _providers  # noqa: E402
import pulse as _pulse  # noqa: E402
import restart_drain as _restart_drain  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _server  # noqa: E402
import task_ledger as _task_ledger  # noqa: E402
import thread_rotation as _tr  # noqa: E402

_MARKER = prompt_reminders.REMINDER_MARKER

ALPHA_TID = "harness:alpha-lead-1"
BETA_TID = "harness:beta-lead-2"
DEN_TID = "harness:den-lead-3"
OTHER_TID = "harness:other-lead-9"
PROJ = "proj-alpha"
CWD = "/srv/repo-alpha"

MANIFEST = {"source": "pulse", "pulse_window": "2026-12-23T05:00:00Z", "drift_commits": 2}
WINDOW = "2026-12-23T05:00:00Z"


def _wake_base(entry, manifest):
    """The pre-B4 ordinary wake message body: header/detail/project/interrupted text.

    Mirrors ``server._wake_pulse_auto_resume_thread``'s composition exactly --
    the parity oracle for every omission path.
    """
    window = str(manifest.get("pulse_window") or manifest.get("saved_at") or "recent")
    drift = int(manifest.get("drift_commits") or 0)
    proj_name = str(entry.get("project_name") or entry.get("project_slug") or "workspace")
    source = str(manifest.get("source") or "pulse").strip().lower()
    if source == "pulse":
        header = "[Pulse Auto-Resume | window: %s | drift: %d]" % (window, drift)
        detail = ("WolfeDen completed its scheduled Pulse checkpoint restart and is "
                  "back online on the latest HEAD.")
    else:
        reason = str(manifest.get("reason") or "Graceful server restart").strip()
        header = "[Pulse Auto-Resume | source: %s | saved_at: %s]" % (source or "api", window)
        detail = "WolfeDen completed a server restart (%s) and is back online." % reason
    msg = (
        "%s\n%s\n"
        "Project: %s. Resume any paused work, check `bd ready --json` / unread inbox, "
        "and continue cleanly."
    ) % (header, detail, proj_name)
    interrupted = [r for r in (entry.get("interrupted_runs") or []) if isinstance(r, dict)]
    if interrupted:
        msg += "\nInterrupted runs at restart:\n" + "\n".join(
            "- %s (%s): %s" % (r.get("id") or "?", r.get("role") or "?", r.get("label") or "")
            for r in interrupted[:8]
        )
    if entry.get("interrupted_self"):
        msg += "\nYour turn was interrupted by the Pulse restart — resume cleanly."
    return msg


def _ordinary_message(entry, manifest):
    """Byte-for-byte what the pre-B4 hook delivered: base + the shared reminder."""
    return prompt_reminders.with_session_init_reminder(_wake_base(entry, manifest))


def _block_of(text):
    start = text.index(_bc.BLOCK_MARKER)
    end = text.index(_bc.BLOCK_END_MARKER) + len(_bc.BLOCK_END_MARKER)
    return text[start:end]


class _StubSrv:
    """Minimal ``srv`` stub: config probe, session rows, runs dir, project state."""

    def __init__(self, *, runs_dir=None, cfg=None, sessions=None,
                 projects_state=None, sessions_raise=False):
        self.RUNS_DIR = runs_dir
        self._cfg = dict(cfg or {})
        self._sessions = list(sessions or [])
        self._sessions_raise = sessions_raise
        self._projects = mock.Mock()
        self._projects.load_projects_state.return_value = projects_state

    def _read_wolfeden_config(self):
        return dict(self._cfg)

    def _list_sessions(self):
        if self._sessions_raise:
            raise OSError("probe failed")
        return list(self._sessions)


# ---------------------------------------------------------------------------
# A. The adapter, wrapper-level: binding rules, omissions, diagnostics, events.
# ---------------------------------------------------------------------------


class PulseResumeBindingAdapterTests(unittest.TestCase):
    """wp-4y0.48 PR2b B4: the pulse-resume bootstrap adapter, wrapper-level.

    No server and no live state: explicit session rows, an optional tmp ledger
    and snapshot inputs, on the 1500-char fresh-launch budget. The woken seat's
    identity is bound from the trusted manifest entry cross-checked against the
    resolved row -- never guessed from the message, the project name or the
    server cwd.
    """

    ENTRY = {
        "lead_thread_id": ALPHA_TID,
        "project_id": PROJ,
        "project_slug": "alpha-app",
        "project_name": "Alpha App",
        "role": "alpha",
    }

    def setUp(self):
        super().setUp()
        self._reset_event_budget()

    def tearDown(self):
        self._reset_event_budget()
        super().tearDown()

    @staticmethod
    def _reset_event_budget():
        _tr._pulse_resume_bootstrap_events_emitted = 0

    @staticmethod
    def _row(tid=ALPHA_TID, role="alpha", project_id=None, cwd=CWD):
        return {"id": tid, "role": role, "project_id": project_id,
                "cwd": cwd, "status": "running"}

    def _inject(self, entry=None, base=None, *, thread_id=None, sessions=None,
                srv=None, diagnostics=None, **kwargs):
        entry = self.ENTRY if entry is None else entry
        tid = ALPHA_TID if thread_id is None else thread_id
        if base is None:
            base = _wake_base(entry, MANIFEST)
        kwargs.setdefault("snapshot", {})
        kwargs.setdefault("unread_inbox_count", 0)
        return _tr.inject_pulse_resume_bootstrap_context(
            base, entry=entry, thread_id=tid, srv=srv, diagnostics=diagnostics,
            sessions=sessions, **kwargs)

    def _assert_ordinary(self, out, entry):
        self.assertEqual(out, _ordinary_message(entry, MANIFEST))
        self.assertNotIn(_bc.BLOCK_MARKER, out)
        self.assertEqual(out.count(_MARKER), 1)

    def _reasons(self, diags):
        return [str(d.get("reason") or "") for d in diags if isinstance(d, dict)]

    def test_bound_identity_prepends_canonical_block_with_one_reminder(self):
        diags = []
        with mock.patch.object(_tr, "build_launch_bootstrap_payload",
                               wraps=_tr.build_launch_bootstrap_payload) as spy:
            out = self._inject(sessions=[self._row()], diagnostics=diags)
        kw = spy.call_args.kwargs
        self.assertEqual(kw.get("thread_id"), ALPHA_TID)
        self.assertEqual(kw.get("role"), "alpha")
        self.assertEqual(kw.get("project_id"), PROJ)
        self.assertEqual(kw.get("cwd"), CWD)
        self.assertTrue(out.startswith(_bc.BLOCK_MARKER), out[:80])
        block = _block_of(out)
        self.assertIn("Bootstrap contract v%d | role: alpha | project: %s"
                      % (_bc.BOOTSTRAP_CONTRACT_VERSION, PROJ), block)
        self.assertIn("Critical checklist (role: alpha):", block)
        # The header/detail/project text survives verbatim after the block.
        self.assertTrue(out.endswith(_wake_base(self.ENTRY, MANIFEST)))
        self.assertEqual(out.count(_MARKER), 1)
        for bad in ("session_not_found", "ambiguous_session_binding",
                    "role_binding_mismatch", "project_binding_mismatch",
                    "sessions_probe_failed", "block_render_failed",
                    "thread_binding_missing", "thread_binding_mismatch"):
            self.assertNotIn(bad, self._reasons(diags))

    def test_bound_row_role_used_when_entry_states_only_project(self):
        entry = {"lead_thread_id": ALPHA_TID, "project_id": PROJ,
                 "project_name": "Alpha App"}
        out = self._inject(entry=entry, sessions=[self._row(role="alpha")])
        block = _block_of(out)
        self.assertIn("Bootstrap contract v%d | role: alpha | project: %s"
                      % (_bc.BOOTSTRAP_CONTRACT_VERSION, PROJ), block)
        self.assertEqual(out.count(_MARKER), 1)

    def test_stale_entry_omits_message_and_reports_bounded_event(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runs = pathlib.Path(tmp)
            srv = _StubSrv(runs_dir=runs)
            diags = []
            out = self._inject(srv=srv, sessions=[], diagnostics=diags)
            self._assert_ordinary(out, self.ENTRY)
            self.assertIn({"stage": "pulse_resume_bootstrap",
                           "reason": "session_not_found"}, diags)
            ev_path = runs / "alpha-lead-1.events.jsonl"
            self.assertTrue(ev_path.is_file(), "bounded diagnostic event expected")
            raw = ev_path.read_text(encoding="utf-8")
            ev = json.loads(raw.strip())
            self.assertEqual(ev["type"], "harness_pulse_resume_bootstrap")
            self.assertEqual(ev["direction"], "diagnostic")
            self.assertEqual(ev["reason"], "session_not_found")
            self.assertTrue(ev["prompt_delivered_unchanged"])
            self.assertTrue(ev["timestamp"].endswith("Z"))
            # Content-free: no prompt, thread, project or cwd content.
            self.assertNotIn(PROJ, raw)
            self.assertNotIn(ALPHA_TID, raw)
            self.assertNotIn(CWD, raw)

    def test_duplicate_rows_are_ambiguous_and_omit(self):
        diags = []
        row = self._row()
        out = self._inject(sessions=[dict(row), dict(row)], diagnostics=diags)
        self._assert_ordinary(out, self.ENTRY)
        self.assertIn("ambiguous_session_binding", self._reasons(diags))

    def test_role_mismatch_omits_rather_than_picks_a_side(self):
        diags = []
        out = self._inject(sessions=[self._row(role="beta")], diagnostics=diags)
        self._assert_ordinary(out, self.ENTRY)
        self.assertIn("role_binding_mismatch", self._reasons(diags))

    def test_unbound_role_omits(self):
        entry = {"lead_thread_id": ALPHA_TID, "project_id": PROJ,
                 "project_name": "Alpha App"}
        diags = []
        out = self._inject(entry=entry, sessions=[self._row(role="")], diagnostics=diags)
        self._assert_ordinary(out, entry)
        self.assertIn("ambiguous_session_binding", self._reasons(diags))

    def test_thread_projects_conflict_omits(self):
        srv = _StubSrv(projects_state={"thread_projects": {ALPHA_TID: "proj-other"}})
        diags = []
        out = self._inject(srv=srv, sessions=[self._row(project_id=None)],
                           diagnostics=diags)
        self._assert_ordinary(out, self.ENTRY)
        self.assertIn("project_binding_mismatch", self._reasons(diags))

    def test_thread_projects_fallback_binds_one_sided_state(self):
        srv = _StubSrv(projects_state={"thread_projects": {ALPHA_TID: PROJ}})
        out = self._inject(srv=srv, sessions=[self._row(project_id=None)])
        block = _block_of(out)
        self.assertIn("project: %s" % PROJ, block)
        self.assertEqual(out.count(_MARKER), 1)

    def test_den_sentinel_binds_projectless(self):
        entry = {"lead_thread_id": DEN_TID, "project_id": "den",
                 "project_slug": "den", "project_name": "Den Lead",
                 "role": "den_lead"}
        srv = _StubSrv()
        with mock.patch.object(_tr, "build_launch_bootstrap_payload",
                               wraps=_tr.build_launch_bootstrap_payload) as spy:
            out = self._inject(entry=entry, thread_id=DEN_TID,
                               sessions=[self._row(tid=DEN_TID, role="den_lead")],
                               srv=srv)
        self.assertEqual(spy.call_args.kwargs.get("project_id"), None)
        self.assertEqual(spy.call_args.kwargs.get("thread_id"), DEN_TID)
        block = _block_of(out)
        self.assertIn("Bootstrap contract v%d | role: den_lead | project: (none)"
                      % _bc.BOOTSTRAP_CONTRACT_VERSION, block)
        self.assertTrue(out.endswith(_wake_base(entry, MANIFEST)))
        self.assertEqual(out.count(_MARKER), 1)

    def test_den_conflict_with_real_project_omits(self):
        entry = {"lead_thread_id": DEN_TID, "project_id": "den",
                 "project_name": "Den Lead", "role": "den_lead"}
        srv = _StubSrv(projects_state={"thread_projects": {DEN_TID: "proj-x"}})
        diags = []
        out = self._inject(entry=entry, thread_id=DEN_TID, srv=srv,
                           sessions=[self._row(tid=DEN_TID, role="den_lead")],
                           diagnostics=diags)
        self._assert_ordinary(out, entry)
        self.assertIn("project_binding_mismatch", self._reasons(diags))

    def test_thread_binding_guardrails_omit(self):
        diags1 = []
        out1 = _tr.inject_pulse_resume_bootstrap_context(
            _wake_base(self.ENTRY, MANIFEST), entry=None, thread_id=ALPHA_TID,
            diagnostics=diags1, sessions=[])
        self._assert_ordinary(out1, self.ENTRY)
        self.assertIn("thread_binding_missing", self._reasons(diags1))

        diags2 = []
        entry = dict(self.ENTRY, lead_thread_id=OTHER_TID)
        out2 = self._inject(entry=entry, sessions=[], diagnostics=diags2)
        self._assert_ordinary(out2, self.ENTRY)
        self.assertIn("thread_binding_mismatch", self._reasons(diags2))

    def test_session_probe_failure_omits_with_event(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runs = pathlib.Path(tmp)
            srv = _StubSrv(runs_dir=runs, sessions_raise=True)
            diags = []
            out = self._inject(srv=srv, diagnostics=diags)  # sessions=None -> probe
            self._assert_ordinary(out, self.ENTRY)
            self.assertIn("sessions_probe_failed", self._reasons(diags))
            ev = json.loads((runs / "alpha-lead-1.events.jsonl")
                            .read_text(encoding="utf-8").strip())
            self.assertEqual(ev["reason"], "sessions_probe_failed")

    def test_degenerate_legacy_entry_omits_silently_without_probing(self):
        # The pre-B4 manifest shape states nothing beyond the thread id: an
        # ordinary wake -- omitted WITHOUT a session probe and WITHOUT an event.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runs = pathlib.Path(tmp)
            srv = _StubSrv(runs_dir=runs, sessions_raise=True)
            entry = {"lead_thread_id": ALPHA_TID, "project_name": "Alpha App"}
            diags = []
            out = self._inject(entry=entry, srv=srv, diagnostics=diags)
            self._assert_ordinary(out, entry)
            self.assertIn("session_binding_unbound", self._reasons(diags))
            self.assertEqual(list(runs.glob("*.events.jsonl")), [])
            self.assertEqual(_tr._pulse_resume_bootstrap_events_emitted, 0)

    def test_disabled_config_and_enabled_false_stay_silent(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runs = pathlib.Path(tmp)
            srv = _StubSrv(runs_dir=runs,
                           cfg={"session_context_injection_enabled": False})
            diags = []
            out = self._inject(srv=srv, sessions=[self._row()], diagnostics=diags)
            self._assert_ordinary(out, self.ENTRY)
            self.assertEqual(diags, [{"stage": "pulse_resume_bootstrap",
                                      "reason": "injection_disabled"}])
            out2 = self._inject(sessions=[self._row()], enabled=False)
            self._assert_ordinary(out2, self.ENTRY)
            self.assertEqual(list(runs.glob("*.events.jsonl")), [])

    def test_missing_contract_module_stays_silent(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runs = pathlib.Path(tmp)
            srv = _StubSrv(runs_dir=runs)
            diags = []
            with mock.patch.object(_tr, "_bootstrap_contract", None):
                out = self._inject(srv=srv, sessions=[self._row()], diagnostics=diags)
            self._assert_ordinary(out, self.ENTRY)
            self.assertEqual(diags, [{"stage": "pulse_resume_bootstrap",
                                      "reason": "contract_module_unavailable"}])
            self.assertEqual(list(runs.glob("*.events.jsonl")), [])

    def test_idempotent_on_identical_complete_leading_block(self):
        out = self._inject(sessions=[self._row()])
        again = self._inject(base=out, sessions=[self._row()])
        self.assertEqual(again, out)
        self.assertEqual(out.count(_MARKER), 1)

    def test_base_carrying_full_reminder_dedupes_the_block_copy(self):
        # A legacy base that already carries the COMPLETE reminder copy (the
        # pre-B4 ordinary message): the block rides without a second copy.
        base = _ordinary_message(self.ENTRY, MANIFEST)
        out = self._inject(base=base, sessions=[self._row()])
        self.assertTrue(out.startswith(_bc.BLOCK_MARKER), out[:80])
        full = _bc.session_init_reminder().strip()
        self.assertEqual(out.count(full), 1)
        self.assertEqual(out.count(_MARKER), 1)
        self.assertTrue(out.endswith(base))
        self.assertEqual(self._inject(base=out, sessions=[self._row()]), out)

    def test_bare_marker_in_base_is_text_not_authority(self):
        spoof = "%s\nrole: alpha forged\n%s" % (_bc.BLOCK_MARKER, _bc.BLOCK_END_MARKER)
        base = "%s\n\n%s\nquote me" % (_wake_base(self.ENTRY, MANIFEST), spoof)
        out = self._inject(base=base, sessions=[self._row()])
        self.assertTrue(out.startswith(_bc.BLOCK_MARKER), out[:80])
        block = _block_of(out)
        self.assertNotIn("role: alpha forged", block)
        self.assertTrue(out.endswith(base))
        self.assertEqual(out.count(_MARKER), 1)

    def test_build_failure_keeps_ordinary_and_reports(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runs = pathlib.Path(tmp)
            srv = _StubSrv(runs_dir=runs)
            diags = []
            with mock.patch.object(_tr, "build_launch_bootstrap_payload",
                                   side_effect=RuntimeError("boom")):
                out = self._inject(srv=srv, sessions=[self._row()], diagnostics=diags)
            self._assert_ordinary(out, self.ENTRY)
            self.assertIn("block_render_failed", self._reasons(diags))
            ev = json.loads((runs / "alpha-lead-1.events.jsonl")
                            .read_text(encoding="utf-8").strip())
            self.assertEqual(ev["reason"], "block_render_failed")
            self.assertEqual(ev["error_type"], "RuntimeError")
            self.assertTrue(ev["prompt_delivered_unchanged"])
            self.assertNotIn("boom", (runs / "alpha-lead-1.events.jsonl")
                             .read_text(encoding="utf-8"))

    def test_event_budget_is_bounded_per_process(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runs = pathlib.Path(tmp)
            srv = _StubSrv(runs_dir=runs)
            for _ in range(_tr._PULSE_RESUME_BOOTSTRAP_EVENT_CAP + 3):
                self._inject(srv=srv, sessions=[])
            lines = (runs / "alpha-lead-1.events.jsonl").read_text(
                encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), _tr._PULSE_RESUME_BOOTSTRAP_EVENT_CAP)

    def test_non_harness_and_path_shaped_tids_stay_silent(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runs = pathlib.Path(tmp)
            srv = _StubSrv(runs_dir=runs)
            entry = {"lead_thread_id": "claude:abc-1", "project_id": PROJ,
                     "project_name": "Alpha App", "role": "alpha"}
            out = self._inject(entry=entry, thread_id="claude:abc-1",
                               srv=srv, sessions=[])
            self.assertEqual(out, prompt_reminders.with_session_init_reminder(
                _wake_base(entry, MANIFEST)))
            evil = {"lead_thread_id": "harness:../evil", "project_id": PROJ,
                    "project_name": "Alpha App", "role": "alpha"}
            out2 = self._inject(entry=evil, thread_id="harness:../evil",
                                srv=srv, sessions=[])
            self.assertEqual(out2, prompt_reminders.with_session_init_reminder(
                _wake_base(evil, MANIFEST)))
            self.assertEqual(list(runs.glob("*.events.jsonl")), [])
            self.assertEqual(_tr._pulse_resume_bootstrap_events_emitted, 0)

    def test_foreign_decisions_never_ride_the_woken_seat(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ledger_path = pathlib.Path(tmp) / "ledger.jsonl"
            own = _task_ledger.record_commitment(
                title="Own wake decision",
                kind="decision_card",
                project_id=PROJ,
                thread_id=ALPHA_TID,
                scope="routine",
                roles=["alpha"],
                card_key="ceo:own-wake",
                card_key_explicit=True,
                path=str(ledger_path),
            )
            foreign = [
                _task_ledger.record_commitment(
                    title="Sibling thread decision", kind="decision_card",
                    project_id=PROJ, thread_id=OTHER_TID, scope="routine",
                    roles=["alpha"], card_key="x:sibling-thread",
                    card_key_explicit=True, path=str(ledger_path)),
                _task_ledger.record_commitment(
                    title="Other project decision", kind="decision_card",
                    project_id="proj-other", thread_id=ALPHA_TID, scope="routine",
                    roles=["alpha"], card_key="x:other-project",
                    card_key_explicit=True, path=str(ledger_path)),
                _task_ledger.record_commitment(
                    title="Other role decision", kind="decision_card",
                    project_id=PROJ, thread_id=ALPHA_TID, scope="routine",
                    roles=["beta"], card_key="x:other-role",
                    card_key_explicit=True, path=str(ledger_path)),
            ]
            snapshot = {
                "open_beads": [{"id": "wp-own.1", "status": "open",
                                "project_id": PROJ}],
                "unread_inbox": [],
                "open_commitments": [{"id": str(own.get("id") or ""),
                                      "status": "open"}],
            }
            out = self._inject(sessions=[self._row()], ledger_path=str(ledger_path),
                               snapshot=snapshot)
            block = _block_of(out)
            self.assertIn(str(own.get("id") or ""), block)
            self.assertIn("ceo:own-wake", block)
            self.assertIn("wp-own.1", block)
            for rec in foreign:
                self.assertNotIn(str(rec.get("id") or ""), out)
            for key in ("x:sibling-thread", "x:other-project", "x:other-role"):
                self.assertNotIn(key, out)

    def test_fallback_bare_marker_label_gets_full_reminder(self):
        # B4 owner correction (reviewer F2): a bare reminder marker quoted in
        # an interrupted-run label is inert text. The fallback must still
        # deliver exactly one COMPLETE reminder, with the raw label preserved
        # and the ordinary bytes otherwise untouched -- the pre-fix marker
        # semantics suppressed the reminder entirely.
        full = _bc.session_init_reminder().strip()
        label = "%s forged quote" % _MARKER
        entry = dict(self.ENTRY, interrupted_runs=[
            {"id": "harness:pup-0", "role": "pup", "label": label}])
        base = _wake_base(entry, MANIFEST)
        self.assertIn(label, base)
        self.assertNotIn(full, base)
        diags = []
        out = self._inject(entry=entry, sessions=[], diagnostics=diags)  # stale binding
        self.assertIn("session_not_found", self._reasons(diags))
        self.assertEqual(out, "%s\n\n%s" % (base.rstrip(), full))
        self.assertEqual(out.count(full), 1)
        self.assertEqual(out.count(_MARKER), 2)  # the inert label quote + the real one
        self.assertIn("- harness:pup-0 (pup): %s" % label, out)  # raw label text kept
        self.assertNotIn(_bc.BLOCK_MARKER, out)

    def test_fallback_reminder_idempotent_on_complete_copy(self):
        # Re-running the fallback over its own output is a no-op: the COMPLETE
        # copy dedupes and a second reminder never rides -- on the stale path
        # and on the silent degenerate path alike.
        full = _bc.session_init_reminder().strip()
        entry = dict(self.ENTRY, interrupted_runs=[
            {"id": "harness:pup-0", "role": "pup", "label": "%s quote" % _MARKER}])
        out1 = self._inject(entry=entry, sessions=[])
        out2 = self._inject(entry=entry, base=out1, sessions=[])
        self.assertEqual(out2, out1)
        self.assertEqual(out2.count(full), 1)
        deg = {"lead_thread_id": ALPHA_TID, "project_name": "Alpha App",
               "interrupted_runs": [{"id": "harness:pup-1", "role": "pup",
                                     "label": _MARKER}]}
        base3 = _wake_base(deg, MANIFEST)
        out3 = self._inject(entry=deg, sessions=[])
        self.assertEqual(out3, "%s\n\n%s" % (base3.rstrip(), full))
        out4 = self._inject(entry=deg, base=out3, sessions=[])
        self.assertEqual(out4, out3)
        self.assertEqual(out3.count(full), 1)


# ---------------------------------------------------------------------------
# B. The production hook: exact enqueue payload/count, wake count, one reminder.
# ---------------------------------------------------------------------------


class _B4WakeMixin:
    """Isolated per-test temp dir + hermetic patches (the retro mixin's patch
    set minus the PulseController and HTTP listener: this suite drives the
    wake function and ``run_boot_auto_resume`` directly)."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y048-b4-",
                                                ignore_cleanup_errors=True)
        self.tmp = pathlib.Path(self._tmp.name)
        self.repo_dir = self.tmp / "repo"
        self.repo_dir.mkdir()
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir()
        self.cfg_path = self.tmp / "wolfeden.json"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir()
        self.den_lead_path = self.tmp / "den-lead.json"
        self.alphas_path = self.tmp / "wolfeden-alphas.json"
        self.profiles_path = self.tmp / "wolfeden-profiles.json"
        self.bridge_log_path = self.tmp / "bridge-log.jsonl"
        self.schedules_path = self.tmp / "wolfeden-schedules.json"
        self.resume_path = self.tmp / "pending-restart-resume.json"
        self.tasks_log_dir = self.tmp / "task-logs"
        self.tasks_log_dir.mkdir()

        # Env hygiene: pin the resume manifest + bg-task log dir into the
        # sandbox so nothing can redirect writes to the live home.
        self._saved_env = {}
        for key in ("WOLFEPACK_PENDING_RESTART_RESUME_PATH",
                    "WOLFEPACK_TASKS_LOG_DIR"):
            self._saved_env[key] = os.environ.get(key)
        os.environ.pop("WOLFEPACK_PENDING_RESTART_RESUME_PATH", None)
        os.environ["WOLFEPACK_TASKS_LOG_DIR"] = str(self.tasks_log_dir)

        self.fake_sessions: list = []
        self.restart_calls: list = []
        self.sse_events: list = []

        self.cfg_path.write_text(json.dumps({
            "default_cwd": str(self.repo_dir),
            "pulse_enabled": True,
        }), encoding="utf-8")
        self.alphas_path.write_text(json.dumps({"alphas": []}), encoding="utf-8")
        self.profiles_path.write_text(
            json.dumps(_providers._default_state()), encoding="utf-8")
        self.schedules_path.write_text("[]", encoding="utf-8")

        def _fake_schedule_restart(**kwargs):
            self.restart_calls.append(dict(kwargs))
            return None

        def _fake_publish(event_type, payload):
            self.sse_events.append((event_type, payload))

        def _fake_deliver_bridge(tid, envelope, is_bridge_reply=False):
            return True, ""

        def _fake_boot_den(dl, *, prompt_text="", payload=None):
            return 202, {"ok": True, "id": "harness:den-booted-1"}

        self._patches = [
            mock.patch.object(_server, "DEMO_MODE", False),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path),
            mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path),
            mock.patch.object(_server, "RUNS_DIR", self.runs_dir),
            mock.patch.object(_server, "EXTRA_RUNS_DIRS", []),
            mock.patch.object(_server, "PENDING_RESTART_RESUME_PATH", self.resume_path),
            mock.patch.object(_restart_drain, "PENDING_RESTART_RESUME_PATH",
                              self.resume_path),
            mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path),
            mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir),
            mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path),
            mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path),
            mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path),
            mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.bridge_log_path),
            mock.patch.object(_scheduler, "DEFAULT_SCHEDULES_PATH",
                              self.schedules_path),
            mock.patch.object(_server, "_schedule_server_restart",
                              side_effect=_fake_schedule_restart),
            mock.patch.object(_server, "_execute_server_restart",
                              side_effect=AssertionError("must never execute real restart")),
            mock.patch.object(_server, "_list_sessions",
                              side_effect=lambda *_a, **_kw: list(self.fake_sessions)),
            mock.patch.object(_server, "_is_session_busy", return_value=False),
            mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False),
            mock.patch.object(_server, "_deliver_bridge_message_to_thread",
                              side_effect=_fake_deliver_bridge),
            mock.patch.object(_server, "_boot_den_lead_seat",
                              side_effect=_fake_boot_den),
            mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish",
                              side_effect=_fake_publish),
        ]
        for p in self._patches:
            p.start()

        reset_server_caches()
        _server._RESTART_IN_PROGRESS = False
        if _server._RESTART_LOCK.locked():
            try:
                _server._RESTART_LOCK.release()
            except RuntimeError:
                pass
        _restart_drain.reset_drain_state()
        _tr._pulse_resume_bootstrap_events_emitted = 0

    def tearDown(self):
        _restart_drain.reset_drain_state()
        _server._RESTART_IN_PROGRESS = False
        if _server._RESTART_LOCK.locked():
            try:
                _server._RESTART_LOCK.release()
            except RuntimeError:
                pass
        for p in reversed(self._patches):
            p.stop()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        _tr._pulse_resume_bootstrap_events_emitted = 0
        self._tmp.cleanup()
        super().tearDown()

    def _seed_projects_state(self, projects=None, thread_projects=None):
        self.projects_path.write_text(json.dumps({
            "projects": list(projects or []),
            "thread_projects": dict(thread_projects or {}),
        }), encoding="utf-8")

    def _row(self, tid, role="alpha", project_id=None, cwd=None):
        return {"id": tid, "role": role, "project_id": project_id,
                "cwd": cwd or str(self.repo_dir), "status": "running"}

    def _wake(self, entry, manifest=None, result=None):
        manifest = MANIFEST if manifest is None else manifest
        result = {"drained": 1, "queued": 0} if result is None else result
        with mock.patch.object(_server, "_enqueue_parent_callback",
                               return_value=result) as enq:
            ok = _server._wake_pulse_auto_resume_thread(entry, manifest)
        return ok, enq

    def _write_manifest(self, threads, **extra):
        rec = {
            "saved_at": WINDOW,
            "previous_pid": os.getpid(),
            "mode": "graceful",
            "drain_mode": "den_lead",
            "force": False,
            "reason": "Harness restart",
            "affected_project_ids": [],
            "affected_projects": [],
            "active_runs_at_restart": [],
            "source": "pulse",
            "auto_resume_threads": threads,
            "auto_resume_consumed": False,
        }
        rec.update(extra)
        self.resume_path.write_text(json.dumps(rec), encoding="utf-8")


class ServerWakePayloadParityTests(_B4WakeMixin, unittest.TestCase):
    """The production hook: item envelope, enqueue count and message parity."""

    ENTRY = {
        "lead_thread_id": ALPHA_TID,
        "project_id": PROJ,
        "project_slug": "alpha-app",
        "project_name": "Alpha App",
        "role": "alpha",
    }

    def test_ordinary_wake_item_and_enqueue_unchanged(self):
        # A degenerate legacy entry (pre-B4 manifest shape): the message is
        # byte-identical to the pre-B4 ordinary wake and no event rides.
        entry = {"lead_thread_id": ALPHA_TID, "project_name": "Alpha App",
                 "interrupted_runs": [{"id": "harness:pup-0", "role": "pup",
                                       "label": "Pup 0"}]}
        ok, enq = self._wake(entry)
        self.assertTrue(ok)
        self.assertEqual(enq.call_count, 1)
        self.assertEqual(enq.call_args[0][0], ALPHA_TID)
        self.assertTrue(enq.call_args.kwargs.get("attempt_drain"))
        self.assertEqual(enq.call_args[0][1], {
            "child_id": "pulse:resume:%s" % WINDOW,
            "parent_id": ALPHA_TID,
            "turn_seq": 0,
            "finished_at": "pulse_resume:%s" % WINDOW,
            "message": _ordinary_message(entry, MANIFEST),
            "sender": "pulse_resume",
            "status": "resumed",
        })
        self.assertNotIn(_bc.BLOCK_MARKER, enq.call_args[0][1]["message"])
        self.assertEqual(list(self.runs_dir.glob("*.events.jsonl")), [])

    def test_wake_result_mapping_unchanged(self):
        entry = {"lead_thread_id": ALPHA_TID, "project_name": "Alpha App"}
        cases = [
            ({"drained": 1, "queued": 0}, True),
            ({"drained": 0, "queued": 1, "reason": "parent_busy"}, True),
            ({"drained": 0, "queued": 0}, False),
            (True, True),
            ({}, False),
        ]
        for result, expected in cases:
            ok, _ = self._wake(entry, result=result)
            self.assertIs(ok, expected, "callback result %r must map to %r"
                          % (result, expected))

    def test_bound_wake_enqueues_canonical_block_with_one_reminder(self):
        self.fake_sessions = [self._row(ALPHA_TID, role="alpha", project_id=PROJ)]
        self._seed_projects_state(thread_projects={ALPHA_TID: PROJ})
        entry = dict(self.ENTRY, interrupted_self=True, interrupted_runs=[
            {"id": "harness:pup-0", "role": "pup", "label": "Pup 0"},
            {"id": BETA_TID, "role": "beta", "label": "Beta Lead"},
        ])
        ok, enq = self._wake(entry)
        self.assertTrue(ok)
        self.assertEqual(enq.call_count, 1)
        item = enq.call_args[0][1]
        msg = item["message"]
        base = _wake_base(entry, MANIFEST)
        self.assertTrue(msg.startswith(_bc.BLOCK_MARKER), msg[:80])
        block = _block_of(msg)
        self.assertIn("Bootstrap contract v%d | role: alpha | project: %s"
                      % (_bc.BOOTSTRAP_CONTRACT_VERSION, PROJ), block)
        # The header, reason, interrupted-run and note text survive verbatim.
        self.assertTrue(msg.endswith(base))
        self.assertIn("[Pulse Auto-Resume | window: %s | drift: 2]" % WINDOW, msg)
        self.assertIn("Interrupted runs at restart:", msg)
        self.assertIn("- harness:pup-0 (pup): Pup 0", msg)
        self.assertIn("- %s (beta): Beta Lead" % BETA_TID, msg)
        self.assertIn("Your turn was interrupted by the Pulse restart", msg)
        # Exactly one shared reminder on the bound path.
        self.assertEqual(msg.count(_MARKER), 1)
        # The item envelope is byte-for-byte the pre-B4 shape.
        self.assertEqual(item["child_id"], "pulse:resume:%s" % WINDOW)
        self.assertEqual(item["parent_id"], ALPHA_TID)
        self.assertEqual(item["turn_seq"], 0)
        self.assertEqual(item["finished_at"], "pulse_resume:%s" % WINDOW)
        self.assertEqual(item["sender"], "pulse_resume")
        self.assertEqual(item["status"], "resumed")
        self.assertEqual(set(item), {"child_id", "parent_id", "turn_seq",
                                     "finished_at", "message", "sender", "status"})
        # A successful bind emits no diagnostic event.
        self.assertEqual(list(self.runs_dir.glob("*.events.jsonl")), [])

    def test_stale_binding_hook_keeps_ordinary_and_reports_event(self):
        # The entry states a trusted identity but the session row is gone.
        self.fake_sessions = []
        ok, enq = self._wake(self.ENTRY)
        self.assertTrue(ok)
        msg = enq.call_args[0][1]["message"]
        self.assertEqual(msg, _ordinary_message(self.ENTRY, MANIFEST))
        self.assertEqual(msg.count(_MARKER), 1)
        ev_path = self.runs_dir / "alpha-lead-1.events.jsonl"
        self.assertTrue(ev_path.is_file())
        ev = json.loads(ev_path.read_text(encoding="utf-8").strip())
        self.assertEqual(ev["reason"], "session_not_found")
        self.assertTrue(ev["prompt_delivered_unchanged"])

    def test_stale_binding_bare_marker_label_enqueues_full_reminder(self):
        # B4 owner correction (reviewer F2), ACTUAL-enqueue regression: an
        # invalid binding (no resolved row) AND a bare reminder marker quoted
        # in an interrupted-run label must still enqueue exactly one complete
        # reminder with the raw label preserved; the pre-fix marker semantics
        # suppressed it entirely.
        self.fake_sessions = []
        label = "%s quote" % _MARKER
        entry = {
            "lead_thread_id": ALPHA_TID,
            "project_id": PROJ,
            "project_name": "Alpha App",
            "role": "alpha",
            "interrupted_runs": [{"id": "harness:pup-0", "role": "pup",
                                  "label": label}],
        }
        ok, enq = self._wake(entry)
        self.assertTrue(ok)
        self.assertEqual(enq.call_count, 1)
        item = enq.call_args[0][1]
        msg = item["message"]
        full = _bc.session_init_reminder().strip()
        base = _wake_base(entry, MANIFEST)
        self.assertEqual(msg, "%s\n\n%s" % (base.rstrip(), full))
        self.assertEqual(msg.count(full), 1)
        self.assertIn("- harness:pup-0 (pup): %s" % label, msg)  # raw label kept
        self.assertTrue(msg.startswith("[Pulse Auto-Resume"))
        self.assertNotIn(_bc.BLOCK_MARKER, msg)
        # The item envelope and the bounded event are unchanged.
        self.assertEqual(item["child_id"], "pulse:resume:%s" % WINDOW)
        self.assertEqual(item["sender"], "pulse_resume")
        ev = json.loads((self.runs_dir / "alpha-lead-1.events.jsonl")
                        .read_text(encoding="utf-8").strip())
        self.assertEqual(ev["reason"], "session_not_found")

    def test_config_optout_hook_keeps_ordinary(self):
        self.fake_sessions = [self._row(ALPHA_TID, project_id=PROJ)]
        self.cfg_path.write_text(json.dumps({
            "default_cwd": str(self.repo_dir),
            "session_context_injection_enabled": False,
        }), encoding="utf-8")
        reset_server_caches()
        ok, enq = self._wake(self.ENTRY)
        self.assertTrue(ok)
        msg = enq.call_args[0][1]["message"]
        self.assertEqual(msg, _ordinary_message(self.ENTRY, MANIFEST))
        self.assertEqual(list(self.runs_dir.glob("*.events.jsonl")), [])

    def test_boot_resume_wake_count_and_payloads_unchanged(self):
        # Three manifest entries: a bound Alpha, a stale Beta (no row) and a
        # bound projectless Den Lead. No wake is added, dropped or duplicated.
        self.fake_sessions = [
            self._row(ALPHA_TID, role="alpha", project_id=PROJ),
            self._row(DEN_TID, role="den_lead", project_id=None),
        ]
        self._seed_projects_state(thread_projects={ALPHA_TID: PROJ})
        alpha_entry = {
            "project_id": PROJ, "project_slug": "alpha-app",
            "project_name": "Alpha App", "lead_thread_id": ALPHA_TID,
            "lead_alpha_handle": "torin", "active_run_ids": [], "role": "alpha",
        }
        beta_entry = dict(alpha_entry, lead_thread_id=BETA_TID, role="beta")
        den_entry = {
            "project_id": "den", "project_slug": "den", "project_name": "Den Lead",
            "lead_thread_id": DEN_TID, "role": "den_lead", "active_run_ids": [],
        }
        self._write_manifest([alpha_entry, beta_entry, den_entry],
                             pulse_window=WINDOW)
        with mock.patch.object(_server, "_enqueue_parent_callback",
                               return_value={"drained": 1, "queued": 0}) as enq:
            res = _pulse.run_boot_auto_resume(_server)
        self.assertTrue(res["ran"], res)
        self.assertEqual(res.get("errors"), [])
        self.assertEqual(res.get("woken"), [ALPHA_TID, BETA_TID, DEN_TID])
        self.assertEqual(enq.call_count, 3)
        by_tid = {c[0][0]: c[0][1] for c in enq.call_args_list}
        self.assertEqual(set(by_tid), {ALPHA_TID, BETA_TID, DEN_TID})
        boot_manifest = {"source": "pulse", "pulse_window": WINDOW,
                         "drift_commits": 0}
        for item in by_tid.values():
            self.assertEqual(item["message"].count(_MARKER), 1)
            self.assertEqual(item["sender"], "pulse_resume")
            self.assertEqual(item["turn_seq"], 0)
        alpha_msg = by_tid[ALPHA_TID]["message"]
        self.assertTrue(alpha_msg.startswith(_bc.BLOCK_MARKER))
        self.assertIn("Bootstrap contract v%d | role: alpha | project: %s"
                      % (_bc.BOOTSTRAP_CONTRACT_VERSION, PROJ), _block_of(alpha_msg))
        den_msg = by_tid[DEN_TID]["message"]
        self.assertTrue(den_msg.startswith(_bc.BLOCK_MARKER))
        self.assertIn("project: (none)", _block_of(den_msg))
        # The stale Beta keeps the exact pre-B4 ordinary message + event trace.
        self.assertEqual(by_tid[BETA_TID]["message"],
                         _ordinary_message(beta_entry, boot_manifest))
        ev = json.loads((self.runs_dir / "beta-lead-2.events.jsonl")
                        .read_text(encoding="utf-8").strip())
        self.assertEqual(ev["reason"], "session_not_found")


if __name__ == "__main__":
    unittest.main(verbosity=2)