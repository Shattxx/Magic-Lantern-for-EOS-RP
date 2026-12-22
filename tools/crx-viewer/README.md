# CRX MLV viewer / Lecteur CRX MLV

[English](#english) · [Français](#français)

## English

A Windows viewer and MP4 exporter for the lossless RAW video clips (`.MLV`,
CRX-compressed) recorded by Magic Lantern for EOS RP. It reads the clip as is
(the `.M00`, `.M01` parts are loaded with the main `.MLV`), decodes the shown
frame with `crxdec.exe`, and never modifies the clip.

The interface is in English and French. It follows the Windows display
language; **Preferences > Language** changes it (applies at the next start), and
`CRX_LANG=en` or `CRX_LANG=fr` forces it.

### Window

Laid out like a video editor: the viewer with its transport buttons and timeline
on the left, the settings on the right in four pages, **Clip** (information, dead
pixels, HDR merge), **Colour** (Basic, Curve, HSL / Toning, Detail), **Lens** and
**Export**. Double-click the name of a slider to reset it.

Shortcuts: Space plays, ← / → step one frame, Home / End go to the ends, Ctrl+1 to
Ctrl+4 open the pages, Ctrl+O opens a clip, Ctrl+S saves the frame, Ctrl+E goes to
the export, F11 is full screen.

### Features

- Grading: exposure, light colour temperature (1500–15000 K, like Lightroom /
  MLV App) and tint, contrast, highlights, shadows, whites, blacks, saturation,
  vibrance, clarity, sharpening, tone curve, targeted HSL, split toning,
  `.cube` 1D and 3D LUTs. Preview and export use the same rendering.
- White balance picker: click a neutral area, it renders grey.
- **Dead and hot pixel removal** (on by default), with no per-camera map: the
  photosites the camera sets to zero (about 3000 on the RP, Canon's defect map)
  in every frame, and the hot pixels found in 8 frames spread over the clip.
  Works with any sensor size, bit depth, black level and 2x2 colour filter.
- **Noise reduction with Intel Open Image Denoise** (included), on the RAW
  photosites before demosaicing. Runs on an NVIDIA GPU (CUDA), else an Intel
  GPU (SYCL), else the CPU. A simple filter is available too.
- Lens correction with Lensfun profiles (distortion, vignetting, lateral
  chromatic aberration); the database is downloaded on request.
- **Canon Log 3 / Cinema Gamut output** (Colour page, *Output profile*): a flat
  image that keeps the whole RAW dynamic range, for grading in DaVinci Resolve
  (Colour Space Transform from Canon Cinema Gamut / Canon Log 3, or Canon's
  LUTs). Middle grey lands on code 351 and black on 128 (10-bit), as on Canon
  cameras. Colours use the EOS RP colour matrix (LibRaw / Adobe). Only exposure,
  white balance, noise reduction, sharpening and lens correction apply; the
  export must be 10-bit.
- **HDR merge**: clips recorded in RAW during Canon's HDR movie mode alternate a
  normal and an under-exposed frame (2 EV apart on the RP). They are recognised
  when opened; each pair is aligned and merged on the linear RAW, which gives a
  25p clip with 2 EV more highlights. The whole-stop steps of Canon's automatic
  sensitivity are smoothed out. *HDR merge* in the Clip page turns it off.
- **Rec.709 (calibrated RP colours)** output profile: applies the EOS RP colour
  matrix. The plain Rec.709 profile shows the camera's colours as they are.
- **4K export**: *Size: 4K* enlarges the video to 3840 pixels wide (Lanczos), the
  height follows the clip (1920x800 gives 3840x1600), with adjustable sharpness.
  Meant for YouTube or a 4K edit; it adds no real detail.
- **Preview on the graphics card**, any brand, with OpenGL 3.3: full resolution,
  same colours as the export, settings applied at once. Up to 1 GB of its memory
  holds frames. A card too slow for the clip plays at half resolution and shows full
  resolution when paused. Without OpenGL 3.3 the processor does the preview
  (half resolution); *Preferences > Preview on the graphics card* chooses.
- **Frame cache**: frames are prepared ahead by several processes and kept in
  memory (3 GB at most); a green line under the timeline shows the ready ones.
  *Playback > Prepare frames in the background* turns the idle work off.
- Export to H.264 8-bit, H.265 10-bit (MP4) or ProRes 422 HQ 10-bit (MOV), with
  the CPU (x264/x265/ProRes), NVIDIA NVENC or Intel Quick Sync encoders (FFmpeg
  required).

### Download

The ready-to-use Windows package (`CRX-Viewer-windows-x64.zip`, with `crxdec.exe` and Open Image
Denoise) is attached to the releases of this repository. The repository folder `tools/crx-viewer` holds
the sources only.

### Requirements

- Windows 10 or 11, 64-bit
- Python 3.10 or newer with PySide6 and numpy: `py -m pip install PySide6 numpy`
- FFmpeg (`ffmpeg.exe`) for the export; choose it with **Preferences > Choose ffmpeg.exe…**
- For NVENC, an NVIDIA driver recent enough for your FFmpeg build. Open Image
  Denoise on CUDA works with older drivers.

### Start

Double-click `CRX-Viewer.bat`, or:

```powershell
py lecteur_crx.py "D:\DCIM\M09-2202.MLV"
```

Keep `crxdec.exe` and the `oidn-2.5.1.x64.windows` folder next to
`lecteur_crx.py`.

### Licences and sources

- Viewer (`*.py`): GPL-2.0, like the Magic Lantern repository it comes from.
- `crxdec.exe`: CRX frame decoder from the Magic Lantern EOS R fork (GPL), built
  from `crxdec.cpp` and `Makefile` (included) with LibRaw 0.22.3 statically
  linked. LibRaw is © LibRaw LLC, licensed LGPL-2.1 or CDDL-1.0; its source is
  at <https://www.libraw.org/download>.
- Intel Open Image Denoise 2.5.1: Apache-2.0, unmodified binaries; its licence
  and third-party notices are in `oidn-2.5.1.x64.windows/doc`.
- Lensfun database (downloaded by the viewer): CC BY-SA 3.0.
- No Canon software or firmware is included.

## Français

Un lecteur Windows et exporteur MP4 pour les clips vidéo RAW lossless (`.MLV`
compressés en CRX) enregistrés par Magic Lantern pour EOS RP. Il lit le clip tel
quel (les parties `.M00`, `.M01` sont chargées avec le `.MLV` principal), décode
l'image affichée avec `crxdec.exe` et ne modifie jamais le clip.

L'interface existe en français et en anglais. Elle suit la langue de Windows ;
**Préférences > Langue** la change (au prochain démarrage), et `CRX_LANG=fr` ou
`CRX_LANG=en` l'impose.

### Fenêtre

Disposée comme un logiciel de montage : à gauche le moniteur, ses boutons de
lecture et la timeline ; à droite les réglages en quatre pages, **Clip**
(informations, pixels morts, fusion HDR), **Couleur** (Base, Courbe, HSL / Virage,
Détails), **Objectif** et **Export**. Double-cliquer le nom d'un curseur le remet à
sa valeur d'origine.

Raccourcis : Espace lit, ← / → avancent d'une image, Début / Fin vont aux
extrémités, Ctrl+1 à Ctrl+4 ouvrent les pages, Ctrl+O ouvre un clip, Ctrl+S
enregistre l'image, Ctrl+E va à l'export, F11 passe en plein écran.

### Fonctions

- Réglages : exposition, température de la lumière (1500–15000 K, comme
  Lightroom / MLV App) et teinte, contraste, hautes lumières, ombres, blancs,
  noirs, saturation, vibrance, clarté, netteté, courbe, HSL ciblé, virage
  couleur, LUT `.cube` 1D et 3D. L'aperçu et l'export ont le même rendu.
- Pipette de balance des blancs : cliquer sur une zone neutre la rend grise.
- **Suppression des pixels morts et chauds** (active par défaut), sans carte
  propre à un boîtier : les photosites que le boîtier met à zéro (environ 3000
  sur le RP, la carte des défauts de Canon) dans chaque image, et les pixels
  chauds repérés dans 8 images réparties sur le clip. Marche avec toute taille
  de capteur, profondeur de bits, niveau de noir et matrice 2x2.
- **Réduction du bruit par Intel Open Image Denoise** (fourni), sur les
  photosites RAW avant le dématriçage. Tourne sur GPU NVIDIA (CUDA), sinon GPU
  Intel (SYCL), sinon processeur. Un filtre simple reste disponible.
- Correction optique par profils Lensfun (distorsion, vignettage, aberration
  chromatique latérale) ; la base se télécharge à la demande.
- **Sortie Canon Log 3 / Cinema Gamut** (page Couleur, *Profil de sortie*) :
  image plate qui garde toute la dynamique du RAW, à étalonner dans DaVinci
  Resolve (Color Space Transform depuis Canon Cinema Gamut / Canon Log 3, ou LUT
  Canon). Le gris moyen tombe au code 351 et le noir à 128 (10 bits), comme sur
  les caméras Canon. Les couleurs utilisent la matrice de l'EOS RP (LibRaw /
  Adobe). Seuls l'exposition, la balance des blancs, la réduction du bruit, la
  netteté et la correction optique s'appliquent ; l'export doit être en 10 bits.
- **Fusion HDR** : un clip filmé en RAW pendant le mode HDR movie de Canon alterne
  une image normale et une image sous-exposée (2 EV d'écart sur le RP). Il est
  reconnu à l'ouverture ; chaque paire est alignée et fusionnée sur le RAW
  linéaire, ce qui donne un clip 25p avec 2 EV de hautes lumières en plus. Les
  sauts de sensibilité de l'exposition automatique sont lissés. La case *Fusion
  HDR* de la page Clip la désactive.
- Profil **Rec.709 (couleurs calibrées RP)** : applique la matrice couleur de
  l'EOS RP. Le profil Rec.709 simple montre les couleurs brutes du boîtier.
- **Export 4K** : *Taille : 4K* agrandit la vidéo à 3840 pixels de large
  (Lanczos), la hauteur suit le clip (1920x800 donne 3840x1600), avec une netteté
  réglable. Utile pour YouTube ou un montage 4K ; aucun détail réel n'est ajouté.
- **Aperçu calculé par la carte graphique**, de toute marque, avec OpenGL 3.3 :
  pleine résolution, mêmes couleurs que l'export, réglages appliqués aussitôt.
  Jusqu'à 1 Go de sa mémoire garde des images. Une carte trop lente pour le clip le
  lit en demi-résolution et montre la pleine résolution à l'arrêt. Sans OpenGL 3.3,
  le processeur fait l'aperçu (demi-résolution) ; le choix est dans *Préférences >
  Aperçu calculé par la carte graphique*.
- **Cache d'images** : les images sont préparées d'avance par plusieurs processus
  et gardées en mémoire (3 Go au plus) ; un trait vert sous la timeline montre
  celles qui sont prêtes. *Lecture > Préparer les images en arrière-plan* coupe le
  travail au repos.
- Export H.264 8 bits, H.265 10 bits (MP4) ou ProRes 422 HQ 10 bits (MOV),
  encodeurs CPU (x264/x265/ProRes), NVIDIA NVENC ou Intel Quick Sync (FFmpeg
  nécessaire).

### Téléchargement

Le paquet Windows prêt à l'emploi (`CRX-Viewer-windows-x64.zip`, avec `crxdec.exe` et Open
Image Denoise) est joint aux releases de ce dépôt. Le dossier `tools/crx-viewer` du dépôt ne contient que
les sources.

### Prérequis

- Windows 10 ou 11, 64 bits
- Python 3.10 ou plus récent avec PySide6 et numpy : `py -m pip install PySide6 numpy`
- FFmpeg (`ffmpeg.exe`) pour l'export ; le choisir avec **Préférences >
  Choisir ffmpeg.exe…**
- Pour NVENC, un pilote NVIDIA assez récent pour la version de FFmpeg. Open
  Image Denoise sur CUDA marche avec des pilotes plus anciens.

### Lancement

Double-cliquer sur `CRX-Viewer.bat`, ou :

```powershell
py lecteur_crx.py "D:\DCIM\M09-2202.MLV"
```

Garder `crxdec.exe` et le dossier `oidn-2.5.1.x64.windows` à côté de
`lecteur_crx.py`.

### Licences et sources

- Lecteur (`*.py`) : GPL-2.0, comme le dépôt Magic Lantern dont il fait partie.
- `crxdec.exe` : décodeur d'images CRX du fork Magic Lantern EOS R (GPL),
  compilé à partir de `crxdec.cpp` et du `Makefile` (fournis) avec LibRaw 0.22.3
  intégré. LibRaw est © LibRaw LLC, sous licence LGPL-2.1 ou CDDL-1.0 ; ses
  sources sont sur <https://www.libraw.org/download>.
- Intel Open Image Denoise 2.5.1 : Apache-2.0, binaires non modifiés ; licence
  et mentions des composants tiers dans `oidn-2.5.1.x64.windows/doc`.
- Base Lensfun (téléchargée par le lecteur) : CC BY-SA 3.0.
- Aucun logiciel ni firmware Canon n'est inclus.
