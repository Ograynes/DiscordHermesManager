# Bot Discord autonome / Standalone Discord bot

## Français

Cette version de développement expose `/deploy` sans démarrer la passerelle Discord de Hermes. Utilise un serveur de test en mode Communauté, une application Discord dédiée, et un répertoire d’état local distinct. Suis les [prérequis du bootstrap](bootstrap.md) et autorise les commandes de l’application lors de son installation. Ne lance pas deux clients avec le même bot.

1. Dans un venv Python, exécute `python -m pip install -r requirements-standalone.txt`.
2. Fournis le token localement via `DHM_DISCORD_BOT_TOKEN`. Exécute `python -m dhm_install.standalone --guild-id "$GUILD_ID" --state-dir "$STATE_DIR"` depuis le clone.
3. En tant que propriétaire du serveur, lance `/deploy`. Choisis le périmètre et un rôle OP géré manuellement. Confirme séparément si tu veux enregistrer le choix d’écouter les messages ordinaires. Vérifie l’aperçu, puis confirme ou annule.

Le bot vérifie le propriétaire et les permissions, crée les ressources privées du bootstrap si nécessaire, et conserve les choix dans `gateway-policy.json`. Il n’attribue aucun rôle.

Pour tester la file d’approbation, crée un salon texte dédié, par exemple `#hermes-approbations`. Configure exactement deux dérogations : `@everyone` ne peut pas voir le salon ; le bot, par dérogation individuelle, peut le voir, y écrire et lire son historique. Le propriétaire et les administrateurs Discord peuvent toujours contourner ces restrictions. N’utilise pas ce parcours si cette audience n’est pas acceptable. Active **Message Content Intent** pour l’application, puis démarre le bot avec `--review-channel-id "$REVIEW_CHANNEL_ID"`. Sans cet argument ou sans consentement enregistré dans `/deploy`, aucune demande n’est créée.

La carte contient un lien vers l’original, pas le texte. Les décisions sont persistées localement. Par défaut, le bot ne transmet rien à Hermes et ne monte pas les panneaux.

**Réponse seule, expérimental :** utilise le runtime Hermes construit avec le [bundle épinglé](../compat/README.md), un compte de service dédié non-root et un `HERMES_HOME` absolu, privé et appartenant à ce compte. Ajoute `--reply-profile "$HERMES_HOME"` au démarrage avec `--review-channel-id`. Dans le profil jetable, configure `model.provider: custom`, `model.default` et `model.base_url` vers un serveur Chat Completions sur `127.0.0.1` ou `::1`, sans clé. Le serveur local doit être de confiance, sans outils ni relais réseau. Après un accord de propriétaire, seul le texte exact est transmis ; ni historique, ni pièces jointes, ni outils, ni secours distant. La réponse référence l’original, sans notifier les mentions. Les anciennes cartes de test ne déclenchent pas ce mode. Une purge ou une dérive détectée avant publication bloque la réponse, mais ne reprend pas un texte déjà transmis.

Active également **Server Members Intent** pour autoriser la lecture REST de la liste des membres. Le bot compare les audiences du salon source et du salon de revue entre la création de la carte et l’accord. Une dérive constatée invalide la carte. Pour ce jalon, la revue se limite aux salons texte/annonces et aux fils publics dont l’audience peut être vérifiée dans un serveur de moins de 1 000 membres. Les fils privés et les listes incomplètes sont refusés. Les contrôles sont des lectures distinctes, pas une transaction Discord atomique. Seule l’empreinte de l’audience est conservée.

Le propriétaire peut lancer `/purger-demandes`, laisser `id-membre` vide pour viser tout le serveur ou fournir l’identifiant Discord exact d’une personne, même si elle a quitté le serveur. Confirme dans la fenêtre privée sous deux minutes. La purge révoque les demandes en attente et les réponses non publiées ; les cartes existantes restent visibles mais inactives. Pour arrêter la revue immédiatement, ouvre `/deploy` et choisis **Arrêter la revue des messages**. Cela ne reprovisionne pas les salons. Les anciennes cartes ne redeviennent pas valides si la revue est réactivée. Pour fermer aussi l’abonnement Gateway au contenu des messages, redémarre le bot sans `--review-channel-id`.

Avant de revenir à une version du bot qui ne connaît que `/deploy`, retire uniquement la commande de guilde `purge-reviews` de cette application Discord dédiée, puis vérifie que `/deploy` reste enregistré. L’ancienne version refuse de démarrer tant qu’elle voit une commande de guilde inconnue. Ne supprime ni les ressources provisionnées ni le répertoire d’état.

## English

This development build exposes `/deploy` without starting the Hermes Discord adapter. Use a Community test server, a dedicated Discord application, and a separate local state directory. Follow the [bootstrap prerequisites](bootstrap.md) and allow application commands when installing the app. Do not run two clients with the same bot.

1. In a Python virtual environment, run `python -m pip install -r requirements-standalone.txt`.
2. Provide the token locally via `DHM_DISCORD_BOT_TOKEN`. From the clone, run `python -m dhm_install.standalone --guild-id "$GUILD_ID" --state-dir "$STATE_DIR"`.
3. As the server owner, run `/deploy`. Choose the scope and a manually managed OP role. Confirm ordinary-message access separately if you want to save that choice. Review the preview, then confirm or cancel.

The bot verifies the owner and permissions, creates private bootstrap resources as needed, and saves the choices in `gateway-policy.json`. It does not assign roles.

To test the review queue, create a dedicated text channel, such as `#hermes-approbations`. Set exactly two overwrites: deny View Channel to `@everyone`, then allow the bot as an individual member to view, send, and read message history. The owner and Discord administrators can still bypass these restrictions. Do not use the queue if this audience is unacceptable. Enable **Message Content Intent** for the application, then start the bot with `--review-channel-id "$REVIEW_CHANNEL_ID"`. The bot creates no requests without this argument and consent recorded through `/deploy`.

The card links to the original message without copying the text. Decisions are saved locally. By default, the bot does not send anything to Hermes or mount the panels.

**Experimental reply-only mode:** use the Hermes runtime built with the [pinned bundle](../compat/README.md), a dedicated non-root service account and an absolute, private `HERMES_HOME` owned by that account. Start with `--reply-profile "$HERMES_HOME"` and `--review-channel-id`. In the disposable profile set `model.provider: custom`, `model.default`, and `model.base_url` to a Chat Completions server on `127.0.0.1` or `::1`, without a key. The local server must be trusted, with no tool execution or network forwarding. After owner approval the bot sends only the exact text: no history, attachments, tools, or remote fallback. It replies to the original message with mentions disabled. Older dry-run cards cannot trigger this mode. Purge or drift detected before publication stops the reply, but cannot take back text already sent to the model.

Also enable **Server Members Intent** to permit REST membership reads. The bot compares the source and review channel audiences between publishing the card and approving it. Observed drift invalidates the card. This milestone only reviews text/announcement channels and public threads whose audience can be verified in a server with fewer than 1,000 members. Private threads and incomplete rosters fail closed. These checks are separate reads, not an atomic Discord transaction. Only the audience fingerprint is stored.

The owner can run `/purge-reviews` and omit `member-id` for a server-wide purge, or enter the exact Discord user ID, even if the person left the server. Confirm in the private dialog within two minutes. Purging revokes pending requests and unpublished replies; existing cards remain visible but inactive. To stop review immediately, open `/deploy` and choose **Stop ordinary-message review**. This does not reprovision channels. Re-enabling review does not make old cards valid again. To close the Gateway subscription to message content as well, restart the bot without `--review-channel-id`.

Before rolling back to a build that only knows `/deploy`, remove just the `purge-reviews` guild command from the dedicated Discord application, then verify that `/deploy` is still registered. The older build refuses to start while an unknown guild command exists. Do not remove the provisioned resources or state directory.