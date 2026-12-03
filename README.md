# ETU-AI

ETU-AI est un assistant destiné aux étudiants du BUT Informatique. L’application propose une interface de chat locale, des modèles exécutés sur la machine avec MAIA-Beacon et des fournisseurs d’IA configurables. Elle fonctionne comme application Windows installable ou depuis les sources.

> **Licence :** ETU-AI est distribué sous [CC BY-NC 4.0](LICENSE). Vous pouvez le copier, le modifier et publier des forks avec attribution, pour un usage non commercial. Toute exploitation commerciale est interdite sans autorisation écrite distincte. Cette licence ne remplace pas celles des dépendances tierces.

## Choisir une installation

| Besoin | Parcours |
| --- | --- |
| Utiliser ETU-AI sous Windows | Télécharger `ETU-AI-Setup-<version>.exe` dans [Releases](https://github.com/etu-aix/ETU-AI/releases), puis suivre l’assistant d’installation. |
| Développer ou lancer depuis les sources | Suivre [Installation depuis les sources](#installation-depuis-les-sources). |

Le setup Windows inclut Python et les dépendances de l’application ; ni Python ni une connexion réseau ne sont nécessaires pour installer et démarrer l’application. Les modèles et le moteur d’inférence se préparent ensuite depuis l’assistant de configuration ou **Paramètres → Installation**. Le setup crée un raccourci facultatif sur le bureau et permet de lancer ETU-AI à la fin de l’installation.

## Configuration requise

- Windows 10 ou 11 en 64 bits pour le setup fourni.
- Pour les sources : Python 3.11 ou version compatible avec les dépendances épinglées ; PowerShell est utilisé dans les exemples Windows.
- Un modèle local nécessite suffisamment de mémoire vive ou vidéo selon sa taille. Il est aussi possible de configurer un fournisseur distant dans **Paramètres → Fournisseurs IA et clés API**.
- Une connexion Internet est nécessaire pour télécharger le moteur, les modèles et les mises à jour, ainsi que pour les fonctions qui consultent des services en ligne.

## Installation depuis les sources

Depuis la racine du dépôt, sous Windows :

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-app.txt
.\.venv\Scripts\python.exe run_launcher.py
```

Le lanceur démarre le serveur local puis ouvre l’interface dans le navigateur. Au premier démarrage, l’assistant de configuration aide à préparer Beacon et un modèle ; vous pouvez aussi le différer et configurer un fournisseur API.

Pour activer la fenêtre compagnon en développement, installez les dépendances de bureau dans le même environnement :

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
```

Le lanceur démarre alors aussi le compagnon. Pour l’ouvrir directement : ` .\.venv\Scripts\python.exe companion.py --show` (sans l’espace initial dans la commande). La compilation facultative de son exécutable est décrite dans le script `tools/build_companion.ps1`.

## Utilisation

1. Au premier lancement, suivez l’assistant ou choisissez **Plus tard**.
2. Pour l’IA locale, préparez Beacon et téléchargez un modèle dans **Paramètres → Installation**. Les modèles GGUF et les fichiers vision compatibles sont gérés séparément.
3. Pour un fournisseur distant, ouvrez **Paramètres → Fournisseurs IA et clés API**, renseignez le fournisseur et ses identifiants, puis sélectionnez le modèle dans le chat. Les frais éventuels sont ceux du fournisseur ; une clé API OpenAI est facturée séparément d’un abonnement ChatGPT.
4. Créez une conversation et choisissez le profil et le modèle voulus. Les profils ETU-AI, ETU Code et ETU Maths sont fournis ; des profils personnalisés sont aussi possibles.
5. Utilisez **＋** ou le glisser-déposer pour joindre des documents et images pris en charge. Leur contenu peut être transmis au fournisseur distant actif. Les limites détaillées figurent dans l’application.

Les conversations et réglages sont conservés localement. Le Wiki permet d’indexer des documents Markdown et de les consulter dans le chat ; sa configuration, son API et ses options de confidentialité sont expliquées dans [WIKI.md](WIKI.md). Les fonctionnalités locales, les limites des pièces jointes et les fournisseurs pris en charge sont documentés dans l’application et dans les sections spécialisées de ce dépôt.

### Modes de lancement et réseau

Le mode par défaut est **Normal**. Vous pouvez choisir un mode au démarrage :

```powershell
.\.venv\Scripts\python.exe run_launcher.py --mode normal
.\.venv\Scripts\python.exe run_launcher.py --mode local
.\.venv\Scripts\python.exe run_launcher.py --mode server
```

**Local** autorise les origines ETU 2 sur localhost sans exposer les services. **Serveur** expose MAIA-Beacon sur le réseau local au port `11343` ; l’interface et le bridge restent locaux. Beacon n’a pas d’authentification : toute machine pouvant atteindre ce port peut appeler le modèle. N’activez ce mode que sur un réseau de confiance.

Par défaut, l’interface et le bridge écoutent respectivement sur `127.0.0.1:8900` et `127.0.0.1:8901`. Beacon utilise le port `11343`, configurable dans l’assistant ou **Paramètres → Général → MAIA-Beacon**.

## Données et mises à jour

Sous Windows, le chemin d’installation par défaut est `%LOCALAPPDATA%\Programs\ETU-AI`. Les conversations et réglages résident dans `storage/`, les modèles dans `ai-server/models/`, et le moteur dans `ai-server/deps/` par défaut. Les identifiants API sont chiffrés via le coffre système Windows. Sauvegardez le dossier avant toute opération de maintenance importante.

L’application vérifie si une version plus récente est disponible et propose son téléchargement depuis **Paramètres → Installation**. Une mise à jour directe est disponible pour l’installation Windows prise en charge ; depuis les sources, téléchargez le setup et fermez ETU-AI avant de le lancer. Les modèles et données locales sont conservés lors d’une mise à niveau dans le même dossier. L’option **Désinstaller** supprime le moteur et ses dépendances téléchargées, mais conserve les conversations, réglages et modèles.

Les releases peuvent inclure `ETU-AI-Setup-<version>.exe.manifest.json`, qui décrit et signe le paquet Ed25519 pour la mise à jour intégrée, ainsi qu’un fichier `signature-status.txt` indiquant l’état de sa signature Authenticode. Ce dernier renseigne sur la signature Windows de l’exécutable ; il ne remplace pas le manifeste signé utilisé pour authentifier les mises à jour.

## Développement

L’interface active se trouve dans `ui/`. Le backend HTTP est lancé par `api_server.py` ; `run_launcher.py` orchestre le démarrage. Les autres composants principaux sont `ai-server/` (moteur et modèles), `storage/` (données locales), `wiki/` et `integration/` (intégrations, bridge et mises à jour).

Pour exécuter les vérifications du dépôt :

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
node --check ui/app.js
node --check ui/generative-ui.js
node --check ui/etu-bridge.js
```

La publication d’un tag numérique tel que `v1.2.3` déclenche le workflow [Windows setup](.github/workflows/windows-setup.yml), qui construit et vérifie le setup. La signature Ed25519 de release nécessite le secret GitHub `RELEASE_SIGNING_PRIVATE_KEY`. La signature Authenticode est facultative et requiert `WINDOWS_SIGNING_PFX` et `WINDOWS_SIGNING_PASSWORD`. Voir [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) pour les crédits et licences des composants tiers, [ROADMAP.md](ROADMAP.md) pour les évolutions prévues et [ai-server/README.md](ai-server/README.md) pour le moteur.

## Licence et attribution

Le code et les contenus originaux de ce dépôt sont placés sous [Creative Commons Attribution–NonCommercial 4.0 International](LICENSE), avec attribution à **ETU-AI / etu-aix**. Lors d’un partage ou d’un fork, conservez cette attribution, indiquez les modifications et joignez le texte de la licence. Toute vente, intégration dans une offre payante ou autre exploitation commerciale nécessite l’autorisation écrite préalable du titulaire des droits. Les marques, dépendances, fichiers tiers et éléments listés dans `THIRD_PARTY_NOTICES.md` restent soumis à leurs propres conditions.

Pour toute demande d’autorisation commerciale ou question de licence, contactez le titulaire des droits via le dépôt GitHub.
