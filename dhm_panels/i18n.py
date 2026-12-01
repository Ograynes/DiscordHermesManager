"""Catalogue FR/EN des panneaux, modes, erreurs et guides.

Ce module est la source unique des libellés FR/EN du chantier panneaux
(t_61d00120). Les autres chantiers (déploiement `/deploy`, revue) consomment
les clés `deploy.*` et `review.*` sans que leurs gestionnaires soient édités ici :
les chaînes localisées ne changent jamais les clés persistées, les permissions
ni le routage.

Langue : la langue Discord (locale de l'interaction) s'applique aux interactions
privées ; la langue du message s'applique aux réponses aux messages, sauf demande
explicite contraire.
"""

from __future__ import annotations

import re

EN, FR = "en", "fr"
SUPPORTED = (EN, FR)


def normalize_locale(value: object) -> str:
    """Mappe une locale Discord (ex. discord.Locale.french, pas forcément un str) sur en/fr."""
    text = str(getattr(value, "value", value))
    return FR if text.lower().startswith(FR) else EN


_FRENCH_HINTS = re.compile(
    r"[àâäçéèêëîïôöùûüÿœæÀÂÄÇÉÈÊËÎÏÔÖÙÛÜŸŒÆ]"
    r"|\b(le|la|les|un|une|des|du|est|être|pour|avec|sans|sur|dans|pas|plus|vous|nous|merci|bonjour|"
    r"salut|voici|voilà|afin|afin de|peut|être|faire|fait|avoir|tout|tous|cela|ceci)\b",
    re.IGNORECASE,
)


def detect_language(text: object) -> str:
    """Langue d'un message source : français si des indices français probants."""
    if not isinstance(text, str) or not text.strip():
        return EN
    return FR if _FRENCH_HINTS.search(text) else EN


# key -> (en, fr)
CATALOG: dict[str, tuple[str, str]] = {
    # --- Panneaux d'atterrissage ---
    "panel.config.title": ("## Hermes configuration", "## Configuration d'Hermes"),
    "panel.config.body": ("Open private model and fallback controls for this profile.",
                          "Ouvre les contrôles privés de modèle et de secours pour ce profil."),
    "panel.config.button": ("Configuration", "Configuration"),
    "panel.projects.title": ("## Hermes projects", "## Projets Hermes"),
    "panel.projects.body": ("List projects privately or register an approved workspace for this profile.",
                            "Liste les projets en privé ou enregistre un espace de travail approuvé pour ce profil."),
    "panel.projects.list": ("List projects", "Lister les projets"),
    "panel.projects.create": ("Create project", "Créer un projet"),
    "panel.extensions.title": ("## Hermes Plugins & Skills", "## Hermes Plugins et compétences"),
    "panel.extensions.body": ("Open a private inventory for this Hermes profile.",
                              "Ouvre un inventaire privé pour ce profil Hermes."),
    "panel.extensions.plugins": ("Plugins", "Plugins"),
    "panel.extensions.skills": ("Skills", "Compétences"),
    "panel.kanban.title": ("## Kanban", "## Kanban"),
    "panel.kanban.body": ("Inspect status counts for the linked board. Manage tasks in Hermes.",
                          "Consulte les compteurs de statuts du tableau lié. Gère les tâches dans Hermes."),
    "panel.kanban.button": ("Board status", "État du tableau"),
    "panel.execution.title": ("## Execution", "## Exécution"),
    "panel.execution.body": ("Review decisions and execution grants for this server, without message content.",
                             "Consulte les décisions de revue et les accords d'exécution de ce serveur, "
                             "sans le contenu des messages."),
    "panel.execution.button": ("Execution status", "État d'exécution"),
    # --- Panneau de fil : modes, boutons, objectif ---
    "thread.title": ("## Conversation", "## Conversation"),
    "mode.chat.label": ("Chat", "Chat"),
    "mode.plan.label": ("Plan", "Plan"),
    "mode.objective.label": ("Objective", "Objectif"),
    "mode.chat.desc": ("Actions limited to current project permissions.",
                       "Actions limitées aux permissions actuelles du projet."),
    "mode.plan.desc": ("Text-only planning. No agent tools or project writes.",
                       "Planification textuelle seule. Aucun outil d'agent ni écriture de projet."),
    "mode.objective.desc": ("Runs against explicit criteria, using only permitted actions.",
                            "Exécution selon des critères explicites, avec uniquement les actions permises."),
    "mode.chat.restricted": ("Text replies only. No agent tools or project writes.",
                             "Réponses textuelles seules. Aucun outil d'agent ni écriture de projet."),
    "thread.button.refresh": ("Refresh", "Rafraîchir"),
    "thread.button.details": ("Details", "Détails"),
    "thread.button.start": ("Start", "Démarrer"),
    "thread.button.pause": ("Pause", "Pause"),
    "thread.button.resume": ("Resume", "Reprendre"),
    "thread.button.stop": ("Stop", "Arrêter"),
    "phase.running": ("Running", "En cours"),
    "phase.paused": ("Paused", "En pause"),
    "phase.stopped": ("Stopped", "Arrêté"),
    "phase.blocked": ("Blocked", "Bloqué"),
    "phase.complete": ("Complete", "Terminé"),
    "thread.objective.line": ("**{phase}** · {verified}/{total} verified · {steps} steps",
                              "**{phase}** · {verified}/{total} vérifié · {steps} étapes"),
    "thread.objective.criterion": (" (criterion {index})", " (critère {index})"),
    "thread.objective.pending": ("A step is pending.", "Une étape est en attente."),
    "thread.objective.no_backend": ("No objective backend is connected.", "Aucun moteur d'objectif n'est connecté."),
    "thread.evidence.plan": ("**Recorded plan draft — not executed**", "**Brouillon de plan enregistré — non exécuté**"),
    "thread.evidence.document": ("**Verified document evidence** (`{operation}`)\n{size} bytes · SHA-256 `{sha256}`",
                                 "**Preuve de document vérifiée** (`{operation}`)\n{size} octets · SHA-256 `{sha256}`"),
    # --- Formulaire d'objectif ---
    "modal.title": ("Start an objective", "Démarrer un objectif"),
    "modal.goal.label": ("Goal", "Objectif"),
    "modal.goal.desc": ("Plan: <brief>, Read: <approved ID>, or Verify: <approved ID>.",
                        "Plan : <brief>, Read : <ID approuvé>, ou Verify : <ID approuvé>."),
    "modal.criteria.label": ("Success criteria", "Critères de réussite"),
    "modal.criteria.desc": ("Use plan.recorded, document.read, or document.sha256, respectively.",
                            "Utilise plan.recorded, document.read ou document.sha256, respectivement."),
    # --- Blocages d'objectif (clés = Block.name.lower(), persistés en anglais) ---
    "block.denied": ("action no longer permitted", "action non plus permise"),
    "block.failed": ("action failed; check its effects before retrying",
                     "action échouée ; vérifie ses effets avant de réessayer"),
    "block.no_progress": ("no further authorized step or verification",
                          "aucune étape ou vérification autorisée restante"),
    "block.limit": ("step limit reached with unverified criteria",
                    "limite d'étapes atteinte avec des critères non vérifiés"),
    "block.interrupted": ("interrupted step; its effects need reconciliation",
                          "étape interrompue ; ses effets doivent être rapprochés"),
    "block.unsupported_goal": ("use Plan: with a brief, or Read: or Verify: with an approved document ID",
                               "utilise Plan : avec un brief, ou Read : / Verify : avec un ID de document approuvé"),
    "block.unsupported_criterion": ("use exactly the criterion for the selected operation",
                                    "utilise exactement le critère de l'opération choisie"),
    "block.invalid_plan": ("the model did not return a valid plan; no evidence was recorded",
                           "le modèle n'a pas renvoyé de plan valide ; aucune preuve enregistrée"),
    "block.model_unavailable": ("the restricted model request failed; no evidence was recorded",
                                "la requête au modèle restreint a échoué ; aucune preuve enregistrée"),
    "block.worker_replaced": ("the worker was replaced; no inference or evidence will be retried automatically",
                              "le worker a été remplacé ; aucune inférence ni preuve ne sera réessayée automatiquement"),
    "block.document_unavailable": ("the approved document could not be read safely",
                                   "le document approuvé n'a pas pu être lu en sécurité"),
    "block.document_mismatch": ("the document did not match the approved SHA-256",
                                "le document ne correspond pas au SHA-256 approuvé"),
    # --- Erreurs et avis du routeur ---
    "notice.denied": ("These controls are unavailable here or you do not have the configured role.",
                      "Ces contrôles sont indisponibles ici ou vous n'avez pas le rôle configuré."),
    "notice.thread_denied": ("These thread controls are unavailable or your access has changed.",
                             "Ces contrôles de fil sont indisponibles ou votre accès a changé."),
    "notice.panel_unavailable": ("Panel unavailable or the OP role could not be verified.",
                                 "Panneau indisponible ou rôle OP non vérifié."),
    "notice.no_view": ("No data source is connected for this panel.",
                       "Aucune source de données n'est connectée pour ce panneau."),
    "notice.invalid": ("Invalid panel interaction.", "Interaction de panneau invalide."),
    "notice.busy": ("A run is busy. Retry this control after the current step finishes.",
                    "Une exécution est en cours. Réessaie ce contrôle après l'étape en cours."),
    "notice.already": ("This interaction was already processed.", "Cette interaction a déjà été traitée."),
    "notice.form": ("This form is not available. Open Start again.",
                    "Ce formulaire n'est plus disponible. Rouvre Démarrer."),
    "notice.read_failed": ("The data source could not be read.", "La source de données n'a pas pu être lue."),
    "notice.unavailable": ("The panel is temporarily unavailable.", "Le panneau est temporairement indisponible."),
    "notice.config_unreadable": ("The profile configuration could not be read.",
                                 "La configuration du profil n'a pas pu être lue."),
    "editor.saved": ("Saved and verified for this Hermes profile. Open Configuration again to make another change.",
                     "Enregistré et vérifié pour ce profil Hermes. Rouvre Configuration pour un autre changement."),
    "editor.failed": ("The change could not be confirmed. Check Desktop before retrying.",
                      "Le changement n'a pas pu être confirmé. Vérifie dans Desktop avant de réessayer."),
    # --- Erreurs de politique (texte anglais d'origine de modes.py) ---
    "policy.no_objective": ("No objective backend is connected.", "Aucun moteur d'objectif n'est connecté."),
    "policy.mode_first": ("Select Objectif and stop any active objective first.",
                         "Choisis Objectif et arrête d'abord tout objectif actif."),
    "policy.no_grant": ("This thread does not have an objective grant.", "Ce fil n'a pas d'accord d'objectif."),
    "policy.not_available": ("This action is not available in the current state.",
                             "Cette action n'est pas disponible dans l'état courant."),
    "policy.pending": ("A step is pending; wait or stop and reconcile it.",
                       "Une étape est en attente ; attends, ou arrête et rapproche-la."),
    "policy.enter_goal": ("Enter a goal and 1–5 distinct criteria, one per line (200 characters each).",
                          "Saisis un objectif et 1 à 5 critères distincts, un par ligne (200 caractères chacun)."),
    "policy.stop_first": ("Stop the current objective before changing modes.",
                          "Arrête l'objectif en cours avant de changer de mode."),
    "policy.owner_only": ("Only the objective owner can control this run in its bound session.",
                          "Seul le propriétaire de l'objectif peut contrôler cette exécution dans sa session liée."),
    "policy.planning_unavailable": ("Text-only planning is unavailable.",
                                    "La planification textuelle seule n'est pas disponible."),
    "policy.action_not_allowed": ("Action is not allowed in this mode or project.",
                                  "Action non autorisée dans ce mode ou ce projet."),
    "policy.not_runnable": ("Objective is no longer runnable at this revision.",
                            "L'objectif n'est plus exécutable à cette révision."),
    "policy.changed_before_dispatch": ("Objective changed before dispatch.",
                                       "L'objectif a changé avant la distribution."),
    "policy.invalid_thread": ("Invalid objective thread.", "Fil d'objectif invalide."),
    # --- Vues de lecture ---
    "view.config.title": ("## Profile configuration", "## Configuration du profil"),
    "view.config.main": ("Main model configured: {value}", "Modèle principal configuré : {value}"),
    "view.config.fallbacks": ("Configured fallback entries: {count}", "Entrées de secours configurées : {count}"),
    "yes": ("yes", "oui"),
    "no": ("no", "non"),
    "view.kanban.empty": ("No tasks in the scoped board snapshot.",
                          "Aucune tâche dans l'instantané du tableau lié."),
    "view.count": ("- {label}: {count}", "- {label} : {count}"),
    "view.event": ("- {kind}: {result}", "- {kind} : {result}"),
    "view.kanban.status.triage": ("triage", "triage"),
    "view.kanban.status.todo": ("todo", "à faire"),
    "view.kanban.status.scheduled": ("scheduled", "planifié"),
    "view.kanban.status.ready": ("ready", "prêt"),
    "view.kanban.status.running": ("running", "en cours"),
    "view.kanban.status.blocked": ("blocked", "bloqué"),
    "view.kanban.status.review": ("review", "revue"),
    "view.kanban.status.done": ("done", "terminé"),
    "view.kanban.status.archived": ("archived", "archivé"),
    "view.kanban.status.other statuses": ("other statuses", "autres statuts"),
    "view.details.title": ("## Redacted execution activity", "## Activité d'exécution expurgée"),
    "view.details.empty": ("No recorded events for this thread.", "Aucun événement enregistré pour ce fil."),
    "event.kind.Command": ("Command", "Commande"),
    "event.kind.Tool": ("Tool", "Outil"),
    "event.kind.Subagent": ("Subagent", "Sous-agent"),
    "event.kind.Model": ("Model", "Modèle"),
    "event.kind.Model fallback": ("Model fallback", "Secours de modèle"),
    "event.result.started": ("started", "démarré"),
    "event.result.succeeded": ("succeeded", "réussi"),
    "event.result.failed": ("failed", "échoué"),
    "event.result.blocked": ("blocked", "bloqué"),
    # --- Vue Exécution : états de la file d'approbation (clés persistées) ---
    "view.execution.title": ("## Execution decisions", "## Décisions d'exécution"),
    "view.execution.empty": ("No review decisions recorded for this server.",
                             "Aucune décision de revue enregistrée pour ce serveur."),
    "review.state.pending": ("pending", "en attente"),
    "review.state.reply_only": ("reply only", "réponse seule"),
    "review.state.execution": ("execution", "exécution"),
    "review.state.rejected": ("rejected", "refusé"),
    "review.state.claimed_reply": ("reply claimed", "réponse consommée"),
    "review.state.claimed_execution": ("execution claimed", "exécution consommée"),
    "review.state.purged": ("purged", "révoqué"),
    # --- Contrôles projets ---
    "project.no_root": ("Project creation is disabled until an operator configures an approved workspace root.",
                        "La création de projet est désactivée tant qu'un opérateur n'a pas configuré de racine "
                        "approuvée."),
    "project.too_many_forms": ("Too many open project forms. Try again in a few minutes.",
                               "Trop de formulaires de projet ouverts. Réessaie dans quelques minutes."),
    "project.modal.title": ("Create Hermes project", "Créer un projet Hermes"),
    "project.modal.name": ("Project name", "Nom du projet"),
    "project.modal.folder": ("Existing folder key", "Clé de dossier existant"),
    "project.modal.folder_help": ("Use the folder name, not a path.", "Utilise le nom du dossier, pas un chemin."),
    "project.form_unavailable": ("This project form is unavailable. Open Create project again.",
                                 "Ce formulaire de projet n'est plus disponible. Rouvre Créer un projet."),
    "project.scope_changed": ("The role or panel scope changed. Open Create project again.",
                              "Le rôle ou le périmètre du panneau a changé. Rouvre Créer un projet."),
    "project.saved_created": ("Created and verified", "Créé et vérifié"),
    "project.saved_existing": ("Already registered and verified", "Déjà enregistré et vérifié"),
    "project.saved": ("{saved} in this Hermes profile (`{project_id}`).\n{rollout}",
                      "{saved} dans ce profil Hermes (`{project_id}`).\n{rollout}"),
    "project.save_failed": ("Project save could not be verified. Check Desktop before retrying.",
                            "L'enregistrement du projet n'a pas pu être vérifié. Vérifie dans Desktop avant de "
                            "réessayer."),
    # --- Contrôles extensions (Plugins & Skills) ---
    "ext.plugins.title": ("## Hermes Plugins", "## Hermes Plugins"),
    "ext.skills.title": ("## Hermes Skills", "## Hermes Compétences"),
    "ext.showing": ("Showing {shown} of {total} native inventory entries.",
                    "Affiche {shown} entrées d'inventaire natif sur {total}."),
    "ext.inventory_unreadable": ("The local inventory could not be read.",
                                 "L'inventaire local n'a pas pu être lu."),
    "ext.plugins_footer": ("Read-only. Selection is not proof of runtime activation. Manage plugins locally in Hermes.",
                           "Lecture seule. Une sélection ne prouve pas l'activation. Gère les plugins localement "
                           "dans Hermes."),
    "ext.no_toggles": ("Availability on Discord. No locally approved skill toggles are available.",
                       "Disponibilité sur Discord. Aucun basculement de compétence approuvé localement."),
    "ext.placeholder": ("Change skill availability on Discord", "Modifier la disponibilité sur Discord"),
    "ext.enable": ("Enable {name}", "Activer {name}"),
    "ext.disable": ("Disable {name}", "Désactiver {name}"),
    "ext.hint": ("A selection saves immediately, for Discord only. Reopen Skills for each additional change.",
                 "Une sélection s'enregistre immédiatement, pour Discord uniquement. Rouvre Compétences pour "
                 "chaque autre changement."),
    "ext.saved": ("Saved and verified for Discord in this Hermes profile. Reopen Skills to see the change.",
                  "Enregistré et vérifié pour Discord dans ce profil Hermes. Rouvre Compétences pour voir le changement."),
    "ext.failed": ("The skill change could not be confirmed. Check Hermes locally before retrying.",
                   "Le changement de compétence n'a pas pu être confirmé. Vérifie Hermes localement avant de "
                   "réessayer."),
    # --- Éditeur de configuration ---
    "cfg.set_main": ("Set main model", "Définir le modèle principal"),
    "cfg.append_fallback": ("Append a fallback", "Ajouter un secours"),
    "cfg.remove_fallback": ("Remove a fallback", "Retirer un secours"),
    "cfg.move_up": ("Move a fallback up one position", "Monter un secours d'une position"),
    "cfg.current_main": ("Current main route: {label}", "Route principale actuelle : {label}"),
    "cfg.main_locked": ("This main route can only be edited in Desktop or the CLI.",
                        "Cette route principale ne peut être modifiée que dans Desktop ou la CLI."),
    "cfg.fallbacks_locked": ("This fallback list can only be edited in Desktop or the CLI.",
                             "Cette liste de secours ne peut être modifiée que dans Desktop ou la CLI."),
    "cfg.hint": ("A selection saves immediately. Open Configuration again for each additional change.",
                 "Une sélection s'enregistre immédiatement. Rouvre Configuration pour chaque autre changement."),
    # --- Contrôles de fil ---
    "thread.updated": ("Thread controls updated.", "Contrôles du fil mis à jour."),
    "thread.access_changed": ("The panel was not updated because access changed. Use Refresh to check its state.",
                              "Le panneau n'a pas été mis à jour car l'accès a changé. Utilise Rafraîchir pour voir "
                              "son état."),
    "thread.unconfirmed": ("The change or panel update could not be confirmed. Use Refresh before retrying.",
                           "Le changement ou la mise à jour du panneau n'a pas pu être confirmé. Utilise Rafraîchir "
                           "avant de réessayer."),
    "thread.form_unavailable": ("The objective form is unavailable. Use Refresh and try again.",
                                "Le formulaire d'objectif est indisponible. Utilise Rafraîchir et réessaie."),
    "thread.refresh_first": ("Refresh the panel first.", "Rafraîchis d'abord le panneau."),
    "thread.attempt_stopped": ("The attempt was stopped because its access or controls changed. Use Refresh.",
                               "La tentative a été arrêtée car son accès ou ses contrôles ont changé. Utilise "
                               "Rafraîchir."),
    "thread.no_evidence": ("No evidence was recorded because access or controls changed. Use Refresh.",
                           "Aucune preuve n'a été enregistrée car l'accès ou les contrôles ont changé. Utilise "
                           "Rafraîchir."),
    "thread.attempt_stale": ("This attempt is no longer current. Use Refresh.",
                             "Cette tentative n'est plus courante. Utilise Rafraîchir."),
    "thread.panel_access_changed": ("The panel could not be updated because access changed. Use Refresh.",
                                    "Le panneau n'a pas pu être mis à jour car l'accès a changé. Utilise Rafraîchir."),
    "thread.blocked": ("Blocked: {label}. Use Refresh for status.",
                       "Bloqué : {label}. Utilise Rafraîchir pour le statut."),
    "thread.plan_saved": ("Plan draft recorded and verified. Open Details to read it. No plan steps were executed.",
                          "Brouillon de plan enregistré et vérifié. Ouvre Détails pour le lire. Aucune étape du plan "
                          "n'a été exécutée."),
    "thread.document_verified": ("Document verified. Open Details for the recorded byte count and SHA-256.",
                                 "Document vérifié. Ouvre Détails pour le compte d'octets et le SHA-256 enregistrés."),
    # --- Libellés de revue exposés au chantier revue (t_b37ec89e) ---
    "review.decision.reply_only": ("Reply only", "Réponse seule"),
    "review.decision.execution": ("Execute", "Exécution"),
    "review.decision.reject": ("Reject", "Refuser"),
    "review.purge.confirm": ("Confirm revocation", "Confirmer la révocation"),
    "review.purge.cancel": ("Cancel", "Annuler"),
    "review.reply_not_confirmed": ("Reply not confirmed. No automatic retry.",
                                   "Réponse non confirmée. Aucun renvoi automatique."),
    "review.reply_confirmed": ("Reply confirmed in the source channel.",
                               "Réponse confirmée dans le salon source."),
    "review.queue_inactive": ("The review queue is not active.", "La file d'approbation n'est pas active."),
    # --- Libellés de déploiement exposés au chantier déploiement (t_b37ec89e) ---
    "deploy.denied": ("Only the current server owner can use this control.",
                      "Seul le propriétaire actuel du serveur peut utiliser ce contrôle."),
    "deploy.scope": ("Conversation scope", "Périmètre des conversations"),
    "deploy.managed": ("Managed channels", "Salons gérés"),
    "deploy.guild": ("Entire server", "Serveur complet"),
    "deploy.role": ("Select the trusted OP role", "Choisir le rôle OP de confiance"),
    "deploy.listen": ("Request ordinary-message access", "Demander l'écoute des messages ordinaires"),
    "deploy.consent": ("Confirm ordinary-message access", "Confirmer l'écoute des messages ordinaires"),
    "deploy.deploy": ("Confirm deployment", "Confirmer le déploiement"),
    "deploy.cancel": ("Cancel", "Annuler"),
    "deploy.cancelled": ("Deployment cancelled.", "Déploiement annulé."),
    "deploy.role_needed": ("Select a manually managed role other than @everyone.",
                           "Choisis un rôle géré manuellement, autre que @everyone."),
    "deploy.draft": ("Scope: **{scope}**\nOP role: {role}\nOrdinary-message access requested: **{listen}**\n"
                     "OP is a trusted role. No roles are assigned by this command.",
                     "Périmètre : **{scope}**\nRôle OP : {role}\nÉcoute des messages ordinaires demandée : "
                     "**{listen}**\nOP est un rôle de confiance. Cette commande n'attribue aucun rôle."),
    "deploy.disabled": ("Deployment creates the private Discord layout and saves these choices. Message dispatch "
                        "is not connected in this build.",
                        "Le déploiement crée les ressources privées et enregistre ces choix. L'envoi des messages "
                        "à Hermes n'est pas branché dans cette version."),
    "deploy.saved": ("Discord resources verified and policy saved. Hermes dispatch remains disabled.",
                     "Ressources Discord vérifiées et politique enregistrée. L'envoi à Hermes reste désactivé."),
    "deploy.local_reply": ("On approval, Reply only sends the exact text to the local model and replies in the "
                           "source channel. Tool execution is disabled.",
                           "Après accord, Réponse seule envoie le texte exact au modèle local et répond dans le "
                           "salon source. L'exécution avec outils est désactivée."),
    "deploy.saved_reply": ("Discord resources verified and policy saved. Only approved local text replies are "
                           "enabled.",
                           "Ressources Discord vérifiées et politique enregistrée. Seules les réponses locales "
                           "approuvées sont activées."),
    "deploy.failed": ("Deployment failed or the policy changed. Run `/deploy` again to review. Do not delete the "
                      "provisioning journal.",
                      "Le déploiement a échoué ou la politique a changé. Relance `/deploy` pour vérifier. Ne "
                      "supprime pas le journal de provisionnement."),
    "deploy.revoke": ("Stop ordinary-message review", "Arrêter la revue des messages"),
    "deploy.revoked": ("Ordinary-message review stopped. Existing approvals are no longer valid.",
                       "Revue des messages arrêtée. Les accords existants ne sont plus valides."),
    "deploy.yes": ("yes", "oui"),
    "deploy.no": ("no", "non"),
}

# Texte anglais d'origine (modes.py) -> clé de catalogue, pour localiser les PolicyError.
_POLICY_KEYS = {
    "No objective backend is connected.": "policy.no_objective",
    "Select Objectif and stop any active objective first.": "policy.mode_first",
    "This thread does not have an objective grant.": "policy.no_grant",
    "This action is not available in the current state.": "policy.not_available",
    "A step is pending; wait or stop and reconcile it.": "policy.pending",
    "Enter a goal and 1–5 distinct criteria, one per line (200 characters each).": "policy.enter_goal",
    "Stop the current objective before changing modes.": "policy.stop_first",
    "Only the objective owner can control this run in its bound session.": "policy.owner_only",
    "Text-only planning is unavailable.": "policy.planning_unavailable",
    "Action is not allowed in this mode or project.": "policy.action_not_allowed",
    "Objective is no longer runnable at this revision.": "policy.not_runnable",
    "Objective changed before dispatch.": "policy.changed_before_dispatch",
    "Invalid objective thread.": "policy.invalid_thread",
}


def t(lang: str, key: str, **values) -> str:
    """Chaîne localisée ; repli sur l'anglais puis sur la clé elle-même."""
    entry = CATALOG.get(key)
    if entry is None:
        return key
    text = entry[0] if normalize_locale(lang) == EN else entry[1]
    return text.format(**values) if values else text


def policy_text(lang: str, message: str) -> str:
    """Localise une PolicyError connue sans changer son sens ; sinon la renvoie telle quelle."""
    key = _POLICY_KEYS.get(message)
    return t(lang, key) if key is not None else message
