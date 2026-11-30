# DiscordHermesManager

Plugin auto-hébergé pour faire de Discord l’interface principale de Hermes. **En développement : le bootstrap, les panneaux natifs et la synchronisation unidirectionnelle des statuts Kanban ne constituent pas encore le produit complet.** Voir [le guide du bootstrap](docs/bootstrap.md) et [le guide des panneaux](docs/runtime-panels.md). N’activez pas le pont dans un profil de production sur la seule base de ces tests.

Le [guide de préparation du pilote](docs/pilot.md) permet de tester l’installation et de générer une configuration désactivée à partir d’un profil déjà provisionné, sans démarrer le pont. Le [patch source natif](compat/README.md) est inclus dans ce dépôt, sous [licence MIT](LICENSE).

## Périmètre de la v1.0

- **Installation :** installation depuis GitHub sur son propre Hermes. Le token du bot est configuré localement. Après vérification du serveur cible et des droits effectifs du bot, installation et réparation des salons, forums et panneaux sans doublons. L’installateur signale les prérequis Discord qui nécessitent une action manuelle.
- **Interface Discord :** salons de configuration et panneaux Components V2. Boutons, menus et formulaires pour les paramètres, chats, projets, Kanban, options, modèles, plugins et skills. Les commandes slash restent des raccourcis. L’interface web Hermes reste disponible en secours.
- **Projets et chats :** un forum créé automatiquement par projet sous la catégorie `Hermes`, un fil par conversation. Messages et pièces jointes dans les deux sens avec une seule session Hermes, accessible aussi dans Desktop. Les modifications et suppressions Discord sont répercutées sans relancer l’agent. La suppression d’un chat Hermes conserve le fil Discord, le renomme `[DELETED] Titre du chat` et arrête la synchronisation.
- **Historique :** aperçu de l’audience, de la destination et du contenu avant reprise des conversations historiques rattachées à un projet ; aucun déplacement automatique des anciens chats sans projet. Une reprise après interruption ne doit pas créer de doublons.
- **Modèles :** utiliser les réglages natifs `Modèle principal` et `Modèles de secours` du profil Hermes, modifiables depuis Discord et Desktop ; pas de route codée en dur ni de redémarrage. Vérifier séparément les parcours d’abonnement Mistral Vibe, Antigravity et Codex, puis le basculement en conditions de test. Ne pas présenter une API facturée à l’usage comme un abonnement.
- **Kanban :** forum `kanban`, un fil par tâche, tags de statut, fiche mise à jour automatiquement.
- **Accès et activité :** rôle configuré par l’installateur pour déclencher Hermes, utiliser les outils, modifier les réglages et ouvrir les détails d’exécution. Résumé public dans le fil ; détails réservés au rôle : commandes réellement lancées, résultats, erreurs, sous-agents, modèle utilisé et basculement. Pas de secrets, de raisonnements internes ni d’accès implicite aux conversations privées.

### Modes de conversation

Le mode est sélectionnable par fil avec un menu ; le choix reste après redémarrage et est visible avant l’envoi.

- **Chat** : conversation normale, selon les outils et permissions du projet.
- **Plan** : analyser et proposer des étapes ; ne pas modifier le projet ni exécuter des actions à effet de bord. Un passage explicite à l’exécution est requis.
- **Objectif** : définir le résultat et les critères de réussite, exécuter les étapes autorisées, rendre la progression visible, puis vérifier le résultat ou signaler précisément le blocage. Boutons **Pause**, **Reprendre** et **Arrêter** ; aucune extension des permissions par le mode.

### Publication

Les pilotes servent à vérifier la livraison, pas à repousser des fonctions à la v1.1. La v1.0 sera publiée après essai sur une installation vierge, puis vérification du parcours sur un serveur Discord de test : installation répétable, une conversation ancienne et une nouvelle, envoi des deux côtés, permissions, redémarrage, fallback, Kanban, modes et web de secours. Utiliser Conventional Commits et GitHub Actions pour les vérifications reproductibles. Les configurations privées, tokens et historiques ne font pas partie du dépôt.
