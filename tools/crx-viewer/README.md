# CRX MLV viewer / Lecteur CRX MLV

[English](#english) · [Français](#français)

## English

A Windows viewer and MP4 exporter for the lossless RAW video clips (`.MLV`,
CRX-compressed) recorded by Magic Lantern for EOS RP. It reads the clip as is
(the `.M00`, `.M01` parts are loaded with the main `.MLV`), decodes the shown
frame with `crxdec.exe`, and never modifies the clip.

The interface is in English and French. It follows the Windows display
language; the **Language** menu changes it (applies at the next start), and
`CRX_LANG=en` or `CRX_LANG=fr` forces it.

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
- MP4 export, H.264 8-bit or H.265 10-bit, with the CPU (x264/x265), NVIDIA
  NVENC or Intel Quick Sync encoders (FFmpeg required).

### Download

The ready-to-use Windows package (`CRX-Viewer-windows-x64.zip`, with `crxdec.exe` and Open Image
Denoise) is attached to the releases of this repository. The repository folder `tools/crx-viewer` holds
the sources only.

### Requirements

- Windows 10 or 11, 64-bit
- Python 3.10 or newer with PySide6 and numpy: `py -m pip install PySide6 numpy`
- FFmpeg (`ffmpeg.exe`) for the export; choose it with **Choose ffmpeg.exe…**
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
le menu **Langue** la change (au prochain démarrage), et `CRX_LANG=fr` ou
`CRX_LANG=en` l'impose.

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
- Export MP4 H.264 8 bits ou H.265 10 bits, encodeurs CPU (x264/x265), NVIDIA
  NVENC ou Intel Quick Sync (FFmpeg nécessaire).

### Téléchargement

Le paquet Windows prêt à l'emploi (`CRX-Viewer-windows-x64.zip`, avec `crxdec.exe` et Open
Image Denoise) est joint aux releases de ce dépôt. Le dossier `tools/crx-viewer` du dépôt ne contient que
les sources.

### Prérequis

- Windows 10 ou 11, 64 bits
- Python 3.10 ou plus récent avec PySide6 et numpy : `py -m pip install PySide6 numpy`
- FFmpeg (`ffmpeg.exe`) pour l'export ; le choisir avec **Choisir ffmpeg.exe…**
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
