# Copilot Doc Indexer

Conteneur Docker pour NAS Synology qui **extrait le texte** des documents (NAS + flux Actusnews),
le **nettoie pour une IA**, et le **publie sur SharePoint** au format Word avec l'emplacement d'origine
de chaque document, pour que **Microsoft 365 Copilot** puisse s'en servir et citer ses sources.

- Formats : PDF, DOCX, PPTX, XLSX, TXT, MD, HTML (audio, vidéo et images ignorés).
- Moteurs : **MarkItDown** (par défaut, léger) ; **Docling** (optionnel, PDF uniquement, meilleure qualité, 4 Go de RAM libre conseillés).
- Périmètre NAS : dossiers entiers, ou **liste blanche de sous-dossiers** par nom (ex. `<partage>/<client>/<Communication>`).
- Synchronisation incrémentale : nouveaux, modifiés **et supprimés / sortis du périmètre** (retirés de SharePoint).
- Modes : **Arrêt**, **Benchmark** (un lot de X Mo), **Nuit**, **Continu**.
- Source **Actusnews** dédiée (API `api.actusnews.com`) : synchronisation incrémentale avec accusé de réception
  après publication, import de l'historique par année, PDF joints en option ; jamais de suppression.
- Interface d'administration web (port 8080, modifiable) : tableau de bord, documents et erreurs expliquées, journal, sources, configuration.

## Installation sur le Synology (DSM 7.4, Container Manager)

1. **Créer le dossier de données** : `File Station` → `docker` → nouveau dossier `copilot-indexer`.
2. **Container Manager → Projet → Créer** : nom `copilot-indexer`, chemin `/volume1/docker/copilot-indexer`,
   source « Créer docker-compose.yml » et coller [`docker-compose.yml`](docker-compose.yml).
   Remplacer les montages d'exemple `/volume1/dossier1`, `/volume1/dossier2` par les dossiers partagés à indexer
   et renseigner `ADMIN_PASSWORD` (ou définir le mot de passe au premier accès, immédiatement après l'installation).
3. Lancer le projet, puis ouvrir `http://<ip-du-nas>:8080`.

L'image publique `ghcr.io/didouye/copilot-doc-indexer:latest` est construite par la CI à chaque push sur `main`.

### Changer le port

Si le port 8080 est déjà utilisé sur le NAS (erreur « port is already allocated »), modifier **le nombre de gauche**
de la ligne `ports` : `"8095:8080"` → interface sur `http://<ip-du-nas>:8095`. Sur un projet existant :
*Projet → Arrêter → Modifier* (YAML) → *Enregistrer* → *Démarrer*. Éviter 5000/5001 (DSM) et 80/443 ;
ouvrir le port dans le pare-feu DSM s'il est actif.

### Mettre à jour

*Container Manager → Image → Mettre à jour* sur l'image, ou *Projet → Arrêter → Action → Construire*.
Les données (`/volume1/docker/copilot-indexer`) sont conservées.

### Actusnews

*Sources → + Actusnews* : clé API, langue, année de départ de l'historique, PDF joints. L'API filtre par adresse IP :
communiquer à Actusnews l'IP publique du bureau. L'aperçu affiche un exemple brut de publication pour ajuster les
noms de champs (section « Avancé ») si besoin.

### RAM

Le RS422+ est livré avec 2 Go : MarkItDown fonctionne dans ces conditions. Pour activer Docling, ajouter de la
mémoire (8 Go minimum recommandés), puis **Configuration → Moteur Docling → Télécharger les modèles** et cocher
« Activer Docling ».

## Créer l'application SharePoint (Microsoft Entra)

1. [Portail Entra](https://entra.microsoft.com) → **Applications → Inscriptions d'applications → Nouvelle inscription**
   (nom : `Copilot Doc Indexer`, comptes de cet annuaire uniquement).
2. **Certificats et secrets → Nouveau secret client** : copier la *valeur*.
3. **Autorisations d'API → Microsoft Graph → Autorisations d'application** : `Sites.Selected`, puis
   **Accorder le consentement administrateur**.
4. Donner à l'application l'accès en écriture au seul site cible (administrateur SharePoint, PowerShell PnP) :
   ```powershell
   Grant-PnPAzureADAppSitePermission -AppId <client-id> -DisplayName "Copilot Doc Indexer" `
     -Site https://<tenant>.sharepoint.com/sites/<site> -Permissions Write
   ```
   (Alternative plus simple mais plus large : `Sites.ReadWrite.All`.)
5. Dans l'indexeur, **Configuration → Destination** : tenant ID, client ID, secret, URL du site, bibliothèque,
   dossier → **Tester la destination enregistrée**.

## Développement

```bash
uv sync -p 3.12            # ajouter --extra docling pour Docling
uv run pytest -q
DATA_DIR=./data NAS_ROOT=./nas uv run python -m indexer.main
```

Architecture : `src/indexer/` — `sources/` (NAS, flux), `extract/` (moteurs, sous-processus isolé),
`clean.py`, `render.py` (DOCX + provenance), `dest/` (local, SharePoint Graph), `orchestrator.py` (modes,
synchronisation), `web/` (interface).
