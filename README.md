# Le Réveil Gamer

Un journal gaming quotidien, pensé pour être lu sur téléphone : Nintendo, jeux, tech & consoles, bons plans, actualité mondiale et un dossier du jour.

Chaque matin, une notification arrive sur le téléphone. Un appui dessus ouvre le journal du jour.

## Comment ça marche

1. **GitHub Actions** lance le script `scripts/build_journal.py` chaque matin (deux horaires programmés pour suivre le changement d'heure : 07h45 heure de Paris en été comme en hiver).
2. Le script lit une trentaine de flux d'actualité (voir `config.json`), trie les articles par rubrique, écrit le journal dans `docs/` et publie.
3. **GitHub Pages** sert le site : `https://lsalingue-maker.github.io/reveil-gamer/`
4. Le script envoie une **notification ntfy** avec les titres du jour. Un appui sur la notification ouvre le journal ; deux boutons supplémentaires ouvrent l'édition datée et les archives.

**Langue (réglage enregistré)** : les titres et les résumés des sources anglaises sont traduits automatiquement en français (Google Traduction, avec MyMemory en secours). Les traductions sont mises en cache dans `data/translations_cache.json` pour ne pas être refaites. Réglages : `translate_titles_to` et `translate_summaries_to` dans `config.json` (`"fr"` ; mettre `""` pour désactiver).

**Images** : chaque article reprend l'image fournie par son flux RSS (photo de une, vignettes dans les rubriques). Si une image ne se charge pas, elle est masquée proprement. Les images restent hébergées par les sites sources.

Si le téléphone est éteint au moment de l'envoi, la notification reste disponible et arrive à l'allumage.

## Installer la notification sur le téléphone (une seule fois)

1. Installez l'application **ntfy** (gratuite) : Play Store sur Android, App Store sur iPhone.
2. Ouvrez l'application, appuyez sur **+** et saisissez le sujet (topic) : `reveil-gamer-3f0f7b7522640e3c`
3. Appuyez sur **S'abonner**. C'est tout.
4. Android : autorisez les notifications et désactivez l'optimisation de batterie pour ntfy (Paramètres → Applications → ntfy → Batterie → Sans restriction) pour recevoir la notification à l'heure.

Le sujet sert de mot de passe : ne le partagez pas. Il est visible dans `config.json` car le dépôt est public ; s'il est un jour utilisé par quelqu'un d'autre, changez simplement la valeur `ntfy_topic` et abonnez-vous au nouveau sujet.

## Tester / déclencher à la main

- GitHub → onglet **Actions** → **Journal du matin** → **Run workflow** (l'option « Envoyer la notification tout de suite » est cochée par défaut).
- En local : `python3 scripts/build_journal.py --force-notify`
- Sans notification : `python3 scripts/build_journal.py --no-notify`

## Personnaliser

- **Sources** : `config.json`, liste `feeds` (ajouter/retirer un flux RSS). Les catégories sont `nintendo`, `jeux`, `tech`, `bonsplans`, `monde`.
- **Dossiers du jour** : `data/dossiers.json` (textes courts qui tournent chaque jour).
- **Heure de notification** : `notify_after` dans `config.json` (et les horaires `cron` dans `.github/workflows/journal.yml`).
- **Sujet ntfy** : `ntfy_topic` dans `config.json`.
- **Langue des titres et résumés** : `translate_titles_to` et `translate_summaries_to` dans `config.json`.

## Structure

```
config.json                  réglages + liste des flux
data/dossiers.json           les dossiers du jour (rotation quotidienne)
scripts/build_journal.py     générateur du journal + notification
.github/workflows/journal.yml automatisation quotidienne
docs/                        site publié (index.html, archives/, archive.html)
```
