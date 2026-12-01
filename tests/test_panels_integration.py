"""Tests d'intégration t_61d00120 : droits OP, statuts, Plan sans effets de bord,
transitions Pause/Reprise/Arrêt, rapprochement après redémarrage, FR/EN.

Hors ligne : aucune guild Discord ni fournisseur réel.
"""

import json
import tempfile
import unittest
from pathlib import Path

from dhm_panels.components import (APPROVAL_STATES, Action, ConfigSummary, EventKind, EventResult, KanbanStatus,
                                   PublicEvent, config_panel, config_view, custom_id, details_view,
                                   execution_panel, execution_view, kanban_panel, kanban_view, thread_panel)
from dhm_panels.i18n import CATALOG, EN, FR, detect_language, normalize_locale, policy_text, t
from dhm_panels.modes import Block, Mode, Phase, PlanInput, PolicyError, RunPolicy, Scope, StepResult, ThreadStore
from dhm_panels.objective import ObjectiveLedger
from dhm_panels.routes import Binding, PanelRouter, Surface
from test_panels import CONFIG, GUILD, KANBAN, ROLE, THREAD, USER, FakeGrants, interaction, objective, text

EXEC = Scope(GUILD, "203")
BINDINGS = {"400": Binding(THREAD, Surface.THREAD), "402": Binding(CONFIG, Surface.CONFIG),
            "403": Binding(KANBAN, Surface.KANBAN), "404": Binding(EXEC, Surface.EXECUTION)}
NOW = 1_800_000_000


def click(router, number, action, revision=0, *, scope=THREAD, lang=EN, **kwargs):
    return json.loads(json.dumps(router.route(
        interaction(number, action, revision, scope=scope, **kwargs), scope, lang=lang)))


class CatalogTests(unittest.TestCase):
    def test_every_key_has_en_and_fr_and_deploy_review_keys_are_exposed(self):
        self.assertGreater(len(CATALOG), 60)
        for key, (en, fr) in CATALOG.items():
            self.assertTrue(en and fr and isinstance(en, str) and isinstance(fr, str), key)
        # Libellés de déploiement et de revue exposés aux autres chantiers.
        for key in ("deploy.deploy", "deploy.failed", "deploy.role", "review.decision.execution",
                    "review.decision.reply_only", "review.decision.reject", "review.purge.confirm",
                    "review.reply_confirmed", "review.queue_inactive"):
            self.assertIn(key, CATALOG)
            self.assertNotEqual(CATALOG[key][0], CATALOG[key][1], key)
        # Les clés persistées (états, actions) ne changent pas de langue.
        self.assertEqual(t(FR, "review.state.execution"), "exécution")
        self.assertIn("execution", APPROVAL_STATES)

    def test_locale_helpers(self):
        self.assertEqual(normalize_locale("fr"), FR)
        self.assertEqual(normalize_locale("fr-FR"), FR)
        self.assertEqual(normalize_locale("en-US"), EN)
        self.assertEqual(normalize_locale(None), EN)
        self.assertEqual(t("de", "notice.denied"), t(EN, "notice.denied"))  # repli anglais
        self.assertEqual(t(FR, "missing.key"), "missing.key")
        self.assertEqual(detect_language("Bonjour, pouvez-vous vérifier le déploiement ?"), FR)
        self.assertEqual(detect_language("Hello, can you check the deployment?"), EN)
        self.assertEqual(detect_language(""), EN)
        self.assertEqual(policy_text(FR, "No objective backend is connected."), t(FR, "policy.no_objective"))
        self.assertEqual(policy_text(FR, "message inconnu"), "message inconnu")


class LanguageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = ThreadStore(Path(self.tmp.name) / "panels.sqlite3")
        self.router = PanelRouter(ThreadStore(self.store.path), BINDINGS, guild_id=GUILD, role_id=ROLE,
                                  objective_available=True)

    def test_panels_render_in_both_languages_with_stable_custom_ids(self):
        for build in (config_panel, kanban_panel, execution_panel):
            en, fr = build(lang=EN), build(lang=FR)
            self.assertNotEqual(en["components"][0]["components"][0]["content"],
                                fr["components"][0]["components"][0]["content"])
            # Seuls les libellés changent : custom_id et état activé restent identiques.
            self.assertEqual([(c["custom_id"], c["disabled"]) for c in en["components"][0]["components"][1]["components"]],
                             [(c["custom_id"], c["disabled"]) for c in fr["components"][0]["components"][1]["components"]])
        state = self.store.read(THREAD)
        en, fr = thread_panel(state, True, lang=EN), thread_panel(state, True, lang=FR)
        self.assertIn("## Conversation · Chat", text({"data": en}))
        self.assertIn("## Conversation · Chat", text({"data": fr}))
        en_ids = [c["custom_id"] for row in en["components"][0]["components"][1:]
                  for c in row["components"]]
        fr_ids = [c["custom_id"] for row in fr["components"][0]["components"][1:]
                  for c in row["components"]]
        self.assertEqual(en_ids, fr_ids)  # routage identique dans les deux langues
        self.assertIn("Refresh", en["components"][0]["components"][2]["components"][0]["label"])
        self.assertIn("Rafraîchir", fr["components"][0]["components"][2]["components"][0]["label"])

    def test_thread_panel_objective_labels_phases_and_blocks_in_both_languages(self):
        from dataclasses import replace
        from dhm_panels.modes import Objective
        state = self.store.read(THREAD)
        obj = Objective("run-1", USER, "Plan: x", ("plan.recorded",), phase=Phase.PAUSED, verified=(0,), steps=2,
                        pending=False, session_id="s", attempt_id="1", worker_id="w")
        state = replace(state, mode=Mode.OBJECTIVE, objective=obj)
        en, fr = thread_panel(state, True, lang=EN), thread_panel(state, True, lang=FR)
        self.assertIn("**Paused** · 1/1 verified · 2 steps", text({"data": en}))
        self.assertIn("**En pause** · 1/1 vérifié · 2 étapes", text({"data": fr}))
        self.assertIn("Pause", en["components"][0]["components"][2]["components"][1]["label"])
        self.assertIn("Reprendre", fr["components"][0]["components"][2]["components"][2]["label"])
        blocked = replace(obj, phase=Phase.BLOCKED, block=Block.LIMIT, blocked_on=0)
        state = replace(state, objective=blocked)
        self.assertIn("(criterion 1)", text({"data": thread_panel(state, True, lang=EN)}))
        self.assertIn("(critère 1)", text({"data": thread_panel(state, True, lang=FR)}))
        self.assertIn("Step limit reached", text({"data": thread_panel(state, True, lang=EN)}))
        self.assertIn("Limite d'étapes atteinte", text({"data": thread_panel(state, True, lang=FR)}))

    def test_router_replies_in_interaction_language(self):
        class Views:
            def configuration(self, scope, actor):
                return ConfigSummary(True, 2)

            def kanban(self, scope, actor):
                return {KanbanStatus.READY: 2}

            def execution(self, scope, actor):
                return {"pending": 1, "rejected": 3}

            def events(self, scope, actor):
                return (PublicEvent(EventKind.MODEL, EventResult.SUCCEEDED),)

        router = PanelRouter(self.store, BINDINGS, guild_id=GUILD, role_id=ROLE, views=Views())
        en = click(router, 500, Action.CONFIG, scope=CONFIG, message="402", lang=EN)
        fr = click(router, 501, Action.CONFIG, scope=CONFIG, message="402", lang=FR)
        self.assertIn("Main model configured: yes", text(en))
        self.assertIn("Entrées de secours configurées : 2", text(fr))
        self.assertIn("Modèle principal configuré : oui", text(fr))
        self.assertIn("ready: 2", text(click(router, 502, Action.KANBAN, scope=KANBAN, message="403", lang=EN)))
        self.assertIn("prêt : 2", text(click(router, 503, Action.KANBAN, scope=KANBAN, message="403", lang=FR)))
        self.assertIn("rejected: 3", text(click(router, 504, Action.EXECUTION, scope=EXEC, message="404", lang=EN)))
        fr_exec = text(click(router, 505, Action.EXECUTION, scope=EXEC, message="404", lang=FR))
        self.assertIn("en attente : 1", fr_exec)
        self.assertIn("refusé : 3", fr_exec)
        self.assertIn("Model: succeeded", text(click(router, 506, Action.DETAILS, lang=EN)))
        self.assertIn("Modèle : réussi", text(click(router, 507, Action.DETAILS, lang=FR)))
        # Refus d'accès localisé.
        denied_fr = click(router, 508, Action.DETAILS, roles=("999",), lang=FR)
        self.assertIn("indisponibles", text(denied_fr))
        denied_en = click(router, 509, Action.DETAILS, roles=("999",), lang=EN)
        self.assertIn("unavailable", text(denied_en))
        self.assertEqual(denied_fr["data"]["flags"], denied_en["data"]["flags"])

    def test_execution_view_renders_closed_states_only(self):
        en = execution_view({"execution": 2, "purged": 5}, lang=EN)
        fr = execution_view({"execution": 2, "purged": 5}, lang=FR)
        self.assertIn("## Execution decisions", en)
        self.assertIn("execution: 2", en)
        self.assertIn("purged: 5", en)
        self.assertIn("## Décisions d'exécution", fr)
        self.assertIn("exécution : 2", fr)
        self.assertIn("révoqué : 5", fr)
        self.assertIn("Aucune décision", execution_view({}, lang=FR))


class RightsAndStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "panels.sqlite3"
        self.store = ThreadStore(self.path)
        self.ledger = ObjectiveLedger(self.store)
        self.router = PanelRouter(ThreadStore(self.path), BINDINGS, guild_id=GUILD, role_id=ROLE,
                                  objective_available=True, objective=(self.ledger, "sid-1"))
        self.grants = FakeGrants()
        self.policy = RunPolicy(self.store, self.grants, guild_id=GUILD, role_id=ROLE)

    def row(self):
        import sqlite3
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT state FROM panel_threads WHERE scope = ?", (THREAD.key,)).fetchone()

    def select(self, number, mode, lang=EN):
        state = self.store.read(THREAD)
        return click(self.router, number, Action.MODE, state.control_revision, mode=mode.value, lang=lang)

    def test_exact_role_required_in_both_languages(self):
        for lang, expected in ((EN, "unavailable"), (FR, "indisponibles")):
            reply = click(self.router, 600, Action.MODE, mode="plan", roles=("999",), lang=lang)
            self.assertIn(expected, text(reply))
            self.assertEqual(reply["type"], 4)
            self.assertEqual(reply["data"]["flags"], (1 << 15) | (1 << 6))  # privé, V2
        self.assertEqual(self.store.read(THREAD).mode, Mode.CHAT)

    def test_plan_mode_has_no_side_effects_on_business_state(self):
        self.select(600, Mode.PLAN)
        before = self.row()
        seen = []

        class Planner:
            def complete(self, data):
                seen.append(data)
                return "1. inspecter"

        policy = RunPolicy(self.store, self.grants, Planner(), guild_id=GUILD, role_id=ROLE)
        answer = policy.plan(THREAD, USER, PlanInput("décrire", ("instantané autorisé",)))
        self.assertEqual(answer, "1. inspecter")
        self.assertEqual(seen, [PlanInput("décrire", ("instantané autorisé",))])  # données seules, pas d'outils
        self.assertEqual(self.row(), before)  # aucun effet de bord sur l'état métier
        self.assertEqual(self.store.read(THREAD).mode, Mode.PLAN)
        actions = []
        with self.assertRaises(PolicyError):
            policy.chat_action(THREAD, USER, "project.edit", lambda: actions.append("write"))
        self.assertEqual(actions, [])
        # Plan sans moteur d'inférence : fail-closed, toujours sans effet.
        with self.assertRaises(PolicyError):
            self.policy.plan(THREAD, USER, PlanInput("décrire"))
        self.assertEqual(self.row(), before)

    def test_pause_resume_stop_transitions_and_restart_reconciliation(self):
        self.select(600, Mode.OBJECTIVE)
        modal = click(self.router, 601, Action.START, 1)
        self.assertEqual(modal["type"], 9)
        self.assertEqual(modal["data"]["title"], "Start an objective")
        from dhm_panels.components import objective_modal
        self.assertEqual(objective_modal(1, "abc", lang=FR)["data"]["title"], "Démarrer un objectif")
        self.assertEqual(objective_modal(1, "abc", lang=FR)["data"]["custom_id"],
                         objective_modal(1, "abc", lang=EN)["data"]["custom_id"])  # clé persistée stable
        reply = click(self.router, 603, Action.SUBMIT, 1,
                      form=modal["data"]["custom_id"], fields=("Plan: noté", "plan.recorded"))
        self.assertEqual(reply["type"], 7)
        state = self.store.read(THREAD)
        obj = objective(state)
        self.assertEqual((obj.phase, obj.pending, obj.attempt_id), (Phase.RUNNING, True, "603"))
        # Pause : la réservation est invalidée, aucune étape en vol ne peut se régler.
        paused = click(self.router, 604, Action.PAUSE, state.control_revision)
        self.assertIn("**Paused**", text(paused))
        self.assertEqual(objective(self.store.read(THREAD)).phase, Phase.PAUSED)
        self.assertIsNone(self.ledger.attempt(THREAD, "603"))
        # Reprise : nouvelle tentative explicite, l'ancienne ne revient pas.
        resumed = click(self.router, 605, Action.RESUME, self.store.read(THREAD).control_revision, lang=FR)
        self.assertIn("**En cours**", text(resumed))
        state = self.store.read(THREAD)
        self.assertEqual((objective(state).phase, objective(state).attempt_id), (Phase.RUNNING, "605"))
        self.assertIsNone(self.ledger.attempt(THREAD, "603"))
        # Arrêt : confirmé uniquement après transition réelle.
        stopped = click(self.router, 606, Action.STOP, state.control_revision)
        self.assertIn("**Stopped**", text(stopped))
        self.assertEqual(objective(self.store.read(THREAD)).phase, Phase.STOPPED)
        with self.assertRaises(PolicyError):
            self.ledger.control(self.store.read(THREAD), "sid-1", USER, "resume", "607")
        # Redémarrage : un worker de remplacement ne relance rien, il rapproche.
        self.select(607, Mode.OBJECTIVE)
        rev = self.store.read(THREAD).control_revision
        modal2 = click(self.router, 608, Action.START, rev)
        click(self.router, 609, Action.SUBMIT, rev, form=modal2["data"]["custom_id"],
              fields=("Plan: noté", "plan.recorded"))
        replacement = ObjectiveLedger(ThreadStore(self.path))  # nouveau worker_id
        replacement.recover(THREAD, granted=True)
        obj = objective(self.store.read(THREAD))
        self.assertEqual((obj.phase, obj.block), (Phase.BLOCKED, Block.WORKER_REPLACED))

    def test_execution_view_never_leaks_content(self):
        # La vue n'affiche que des états fermés et des compteurs.
        rendered = execution_view({"claimed_execution": 1}, lang=FR)
        self.assertIn("exécution consommée : 1", rendered)
        for secret in ("texte privé", "901", "960", USER):
            self.assertNotIn(secret, rendered)


if __name__ == "__main__":
    unittest.main()
