# DiscordHermesManager

DiscordHermesManager est un plugin auto-hébergé pour administrer un profil Hermes depuis Discord. Le bootstrap vérifie le serveur et crée les ressources privées. Le parcours stable documenté utilise la passerelle Discord Hermes ; le bot autonome en développement peut monter les panneaux sans démarrer cette passerelle.

## Installer le plugin

1. Préparez un profil Hermes et un serveur Discord de test avec le mode Communauté. Le [guide du bootstrap](docs/bootstrap.md) indique les permissions du bot, la commande d'installation et la configuration locale du token.
2. Exécutez `check` avant `provision`. Le bootstrap crée la catégorie `Hermes`, le salon `hermes-config`, le forum `kanban` et le rôle de gestion. Il ne démarre pas la passerelle et n'attribue pas le rôle.
3. Configurez la passerelle native avec le même bot. Suivez le [guide des panneaux](docs/runtime-panels.md) pour afficher les contrôles et les tester avec le rôle exact.

Une [version v1.0.0](https://github.com/Ograynes/DiscordHermesManager/releases/tag/v1.0.0) a été publiée. L'existence du tag ne signifie pas que tous les parcours avancés ont été vérifiés en conditions réelles. Le guide indique comment épingler une révision précise à l'installation.

## Panneaux et Kanban

Les panneaux Components V2 donnent accès à la configuration des modèles, à la gestion des projets et à l'inventaire des plugins et skills. La synchronisation des tâches Kanban et les changements de statut depuis Discord sont des options distinctes. Le [guide des panneaux](docs/runtime-panels.md) précise les droits et les limites de chaque contrôle.

## Bot autonome en développement

Le [guide du bot autonome, en français et en anglais](docs/standalone.md) décrit `/deploy` et la file d’approbation privée à activer séparément. Par défaut aucun texte n’est transmis à Hermes. Le mode expérimental « Réponse seule » permet un tour texte sur un modèle local après accord, sans ouvrir l’exécution ni les fournisseurs distants.

## Pont Discord et Desktop expérimental

Le [pilote du pont natif](docs/pilot.md) reste désactivé par défaut. Il nécessite une révision précise de Hermes et [trois patchs épinglés](compat/README.md). La session partagée, la reprise d'historique, les modes de conversation et le basculement entre fournisseurs font partie du pilote. Ne les activez pas sur un profil de production sans avoir validé le parcours voulu sur un profil jetable.

## Vérification et licence

La CI vérifie les sommes, l'application des patchs et les tests hors ligne. La [liste de validation d'une release](docs/release-checklist.md) sépare ces vérifications des essais sur Discord et auprès des fournisseurs. Le dépôt ne contient ni tokens, ni historique de conversation, ni configuration privée. Le code est sous [licence MIT](LICENSE).