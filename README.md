# DiscordHermesManager

Plugin auto-hébergé pour faire de Discord l’interface principale de Hermes. **Version de développement : la v1.0 n’est pas disponible.** Testez uniquement avec un profil et un serveur Discord dédiés. Le bootstrap configure les ressources nécessaires ; le montage des panneaux requiert la passerelle native et les prérequis du guide.

```sh
hermes plugins install https://github.com/Ograynes/DiscordHermesManager --enable
# Configurer d’abord le token localement, selon docs/bootstrap.md.
hermes discord-hermes-manager check --guild-id "$GUILD_ID"
hermes discord-hermes-manager provision --guild-id "$GUILD_ID"
```

Voir [le guide du bootstrap](docs/bootstrap.md) (dont le mode Communauté et les droits nécessaires), [les panneaux Components V2](docs/runtime-panels.md) et [le pilote du pont natif](docs/pilot.md), désactivé par défaut. Les [patchs natifs](compat/README.md) sont inclus sous [licence MIT](LICENSE).

## Périmètre de la v1.0

- **Installation :** installation depuis GitHub sur son propre Hermes. Le token du bot est configuré localement. Après vérification du serveur cible et des droits effectifs du bot, installation et réparation des salons, forums et panneaux sans doublons. L’installateur signale les prérequis Discord qui nécessitent une action manuelle.
- **Interface Discord :** salons de configuration et panneaux Components V2. Boutons, menus et formulaires pour les paramètres, chats, projets, Kanban, options, modèles, plugins et skills. Les commandes slash restent des raccourcis. L’interface web Hermes reste disponible en secours.
- **Projets et chats :** un forum créé automatiquement par projet sous la catégorie `Hermes`, un fil par conversation. Messages et pièces jointes dans les deux sens avec une seule session Hermes, accessible aussi dans Desktop. Les modifications et suppressions Discord sont répercutées sans relancer l’agent. La suppression d’un chat Hermes conserve le fil Discord, le renomme `[DELETED] Titre du chat` et arrête la synchronisation.
- **Historique :** aperçu de l’audience, de la destination et du contenu avant reprise des conversations historiques rattachées à un projet ; aucun déplacement automatique des anciens chats sans projet. Une reprise après interruption ne doit pas créer de doublons.
- **Modèles :** utiliser les réglages natifs `Modèle principal` et `Modèles de secours` du profil Hermes, modifiables depuis Discord et Desktop ; pas de route codée en dur ni de redémarrage. Le pont accepte les fils HTTP supportés plus les abonnements Vibe (`mistral-vibe-acp`) et Antigravity (`antigravity-subscription-directsdk`) en tours one-shot sans outils ; Codex OAuth est aussi supporté. Le basculement suit l’ordre de la chaîne configurée. Ne pas présenter une API facturée à l’usage comme un abonnement.
- **Kanban :** forum `kanban`, un fil par tâche, tags de statut, fiche mise à jour automatiquement.
- **Accès et activité :** rôle configuré par l’installateur pour déclencher Hermes, utiliser les outils, modifier les réglages et ouvrir les détails d’exécution. Résumé public dans le fil ; détails réservés au rôle : commandes réellement lancées, résultats, erreurs, sous-agents, modèle utilisé et basculement. Pas de secrets, de raisonnements internes ni d’accès implicite aux conversations privées.

### Modes de conversation

Le mode est sélectionnable par fil avec un menu ; le choix reste après redémarrage et est visible avant l’envoi.

- **Chat** : conversation normale, selon les outils et permissions du projet.
- **Plan** : analyser et proposer des étapes ; ne pas modifier le projet ni exécuter des actions à effet de bord. Un passage explicite à l’exécution est requis.
- **Objectif** : définir le résultat et les critères de réussite, exécuter les étapes autorisées, rendre la progression visible, puis vérifier le résultat ou signaler précisément le blocage. Boutons **Pause**, **Reprendre** et **Arrêter** ; aucune extension des permissions par le mode.

[Objectif](docs/runtime-panels.md#opt-in-to-bounded-objectif), désactivé par défaut, peut enregistrer un brouillon de plan (`plan.recorded`), lire un document non secret autorisé (`document.read`) ou vérifier son SHA-256 (`document.sha256`) dans un fil projet autorisé. L’opérateur accorde chaque opération documentaire localement ; seule la preuve de lecture ou de vérification est affichée en privé, jamais le contenu. Aucune étape de plan n’est exécutée et aucun accès aux outils génériques ou au terminal n’est accordé.

### Publication

La CI vérifie les sommes épinglées, l’application des patchs et les tests hors ligne. Le parcours complet reste à valider avant de taguer la v1.0 : notamment **Objectif**, la reprise de l’historique, le basculement sur les abonnements et le test réel Discord ↔ Hermes. Les configurations privées, tokens et historiques ne font pas partie du dépôt.
