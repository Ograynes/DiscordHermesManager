# Sessions canoniques Discord/Desktop

Ce document décrit le chantier `t_768a1c69` : sessions canoniques dans les deux
sens entre Discord et Desktop, construites à partir des contrats communs de
[contrats-integration.md](contrats-integration.md). Les modules concernés sont
`dhm_install/session_sync.py` (registre canonique), `dhm_install/session_discord.py`
(événements Discord et projection vers Discord), `dhm_install/session_desktop.py`
(entrée Desktop et projection d'affichage locale) et `dhm_install/discord.py`
(transport de projection : une seule tentative, lecture ciblée, multipart).
Le raccordement au bot (`dhm_install/standalone.py`) appartient au chantier
`t_b37ec89e` ; les contrôles de fil l'utilisent via le registre (`t_61d00120`).

## Ce qui est livré

- **Registre canonique** (`SessionSync`) : correspondance durable entre un
  `session_id` opaque et stable, le profil, le projet, la portée Discord
  `(guild_id, parent_id, thread_id)` et l'identifiant Desktop. Le `session_id`
  ne se déduit ni du titre ni du dernier message. Résolution dans les deux sens
  (`resolve_discord`, `resolve_discord_event` pour les suppressions brutes dont
  l'événement ne porte pas le parent, `resolve_desktop`).
- **Contexte et pièces jointes conservés jusqu'à suppression** : chaque tour
  garde texte, version, auteur, réponse et fichiers dans `sessions.db`
  (répertoire privé `0700`, base `0600`, `secure_delete`). Les éditions
  remplacent le contenu, les suppressions posent une pierre tombale finale ;
  les fichiers sont effacés avec le tour. Aucune donnée n'est relue chez un
  tiers après suppression locale.
- **Propagation sans rejeu** : `project_next` réserve une opération, applique
  une seule fois, puis ne fait que des lectures ciblées (`readback`). Un
  résultat incertain reste incertain ; rien n'est renvoyé à l'aveugle. Après
  redémarrage, une réservation persistée est rapprochée par lecture seule,
  jamais réappliquée. Une dérive de contenu entre réservation et application
  annule la tentative périmée (`superseded`). Un reçu de projection ne peut
  jamais être ingéré comme identifiant natif d'origine.
- **Audience** : empreinte fraîche relue avant chaque lecture, ingestion,
  projection et confirmation. Un changement d'audience bloque les lectures et
  les nouvelles ingestions, mais une pierre tombale est toujours acceptée pour
  vider le contenu local après révocation. Une projection qui élargirait
  l'audience de la destination est refusée. Les lecteurs Desktop ne voient une
  ligne Discord que si leur ensemble est inclus dans celui de Discord (et
  inversement).
- **Import d'historique** : `preview` calcule un aperçu du contenu, de
  l'audience et de la destination, avec une empreinte ; `import_next` ne
  s'exécute que si l'aperçu rejoué est identique (toute dérive invalide
  l'aperçu et exige une nouvelle confirmation). Le curseur et le tour sont
  validés ensemble, la reprise après interruption continue sans doublon, et
  l'historique importé ne crée jamais de demande d'exécution : ce sont de
  simples lignes de transcription.

## Limites

- **Aucun effacement chez des tiers n'est promis.** Une suppression locale
  propage la pierre tombale dans les projections sous contrôle du service, mais
  ne garantit pas la suppression chez Discord ni chez un autre lecteur ; un
  fichier déjà téléchargé par un lecteur ne peut pas être rappelé.
- **Lectures Discord non atomiques.** Une source modifiée pendant la capture
  fait échouer la capture ; une écriture Discord dont le reçu est perdu reste
  « incertaine » jusqu'à une lecture ciblée, sans renvoi automatique.
- **Plafonds de pièces jointes** : 1 MiB par fichier, 4 MiB par tour, dix
  fichiers par tour, 64 MiB retenus par profil. Au-delà, la pièce est refusée
  ou signalée indisponible. Seules les URL exactes du CDN Discord de la forme
  `/attachments/<fil>/<id>/<nom>` sont téléchargées, sans redirect ni proxy,
  et jamais le jeton du bot n'est transmis au CDN.
- **Fenêtres de lecture** : le transcript retourne au plus les 100 derniers
  tours visibles, les plus récents d'abord dans la limite, puis réordonnés du
  plus ancien au plus récent. Une fenêtre manquée hors de cette limite n'est
  pas rattrapée.
- **Import borné** : 100 tours maximum par aperçu, hors pierres tombales.
- **Fils privés non supportés** : la preuve d'audience refuse les fils privés,
  les listes de membres incomplètes et les guildes dépassant le plafond de
  vérification documenté dans `review_audience.py`.
- **Une seule tentative par transport** : pas de réessaai automatique au niveau
  HTTP ; les 429 et 5xx restent des échecs à rapprocher manuellement.
- **Pas de promesse d'exécution** : aucune projection, édition, suppression ni
  import ne crée de demande d'exécution ; l'état du registre n'autorise aucun
  envoi à lui seul.
- **Ces tests sont hors ligne** : l'API Discord et le CDN sont simulés. Ils ne
  valident pas une guilde réelle, des permissions live ni une recette de bout en
  bout.

## Vérification

`python -B -m unittest discover -s tests -q` : 132 tests, 27 ignorés (mode natif
non actif), aucun échec. Les 18 nouveaux tests de `tests/test_session_sync.py`
couvrent les deux sens, les pièces jointes, les changements d'audience, les
éditions et suppressions, le redémarrage et la reprise d'import.
