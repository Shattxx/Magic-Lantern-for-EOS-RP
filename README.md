# Magic Lantern for EOS RP

Canon EOS RP, firmware 1.7.0 — experimental / expérimental

Based on / basé sur [magiclantern_simplified](https://github.com/reticulatedpines/magiclantern_simplified) (original README / README d'origine : [README-magiclantern.md](README-magiclantern.md)). Download / téléchargement : [Releases](https://github.com/Shattxx/Magic-Lantern-for-EOS-RP/releases).

**CRX viewer for Windows** — watch, grade and export the lossless RAW clips: [description](#crx-viewer-windows) · [download](https://github.com/Shattxx/Magic-Lantern-for-EOS-RP/releases/tag/crx-viewer-2)<br>
**Lecteur CRX pour Windows** — regarder, étalonner et exporter les clips RAW lossless : [description](#lecteur-crx-windows) · [télécharger](https://github.com/Shattxx/Magic-Lantern-for-EOS-RP/releases/tag/crx-viewer-2)

[English](#english) · [Français](#français)

---

## English

Personal Magic Lantern port (based on magiclantern_simplified, `dev` branch) for the Canon EOS RP running firmware
**1.7.0** only.

> **Experimental.** Tested on a single camera. Use at your own risk. If the camera freezes, take the battery out.
> Nothing is ever written to the camera's flash memory: every change to Canon's firmware is made in RAM (ROM pages
> remapped to RAM) and is gone at power-off.

### Defaults at every power-on

| Setting | Value |
|---|---|
| Rec time limit | 4 h (applied 5 s after power-on) |
| RAW video | OFF |
| RAW bit depth | 10-bit |
| RAW compression | Lossless (locked) |
| H burst rate | Canon (5.0 fps) |

### Movie menu

#### Rec time limit
Removes Canon's 29:59 limit on MP4 movie clips.
- Choices: Canon (29:59), 1 min (quick test), 45 min, 1 h, 1h30, 2 h, 3 h, 4 h.
- Default **4 h**, applied automatically 5 s after power-on. A different choice is not saved: back to 4 h at the next
  power-on.
- Works by patching two constants of Canon's firmware in RAM (normal and high frame rate limits).

#### ALL-I (RP)
Brings the EOS R's **ALL-I** compression to Full HD MP4 video (about 88 Mbit/s at 25p, 178 Mbit/s at 50p).
- Choices: OFF / ON (saved).
- Pick **FHD IPB** in Canon's menu, then turn ALL-I (RP) ON. Canon's menus keep showing IPB; ALL-I is set again every
  time they close. IPB is what Canon stores at power-off.
- **Log video settings**: read-only, writes the movie settings and ALL-I events to `ML/LOGS/ALLInn.TXT`.

#### RAW video (RP)
Records **RAW video** as MLV files, compressed **lossless** by Canon's own CRX encoder (the CR3 lossless codec,
bit-exact). Clips are written to `ML/Mddthhmm.MLV`.
- Choices: OFF / ON. **OFF at every power-on.** Movie mode, Canon movie size **FHD 23.98 / 25 / 29.97p** or **4K**.
- While ON, the trigger starts and stops RAW recording, and Canon's H.264 recording cannot start.
- Sub-menu:
  - **Framing** (FHD): *1920x1080* — centred crop of Canon's FHD raw stream (more margin for the card); *Open gate
    2088x1180* — the whole sensor readout (2128x1180, the 40 black columns are flagged outside the active area).
    In 4K the frame is 3728x2008 (active 3608x2008, crop about 1.73x).
  - **Keep frames**: records 1 frame out of N, a "silent burst" through the video path. *Auto* = all frames in FHD,
    1 of 4 in 4K (6.25 fps of 7.2 MP raw at 25p); *All*; *1 of 2* to *1 of 5*; *1 of 2 > 4* = 12.5 fps that falls
    back to 6.25 fps while the buffer is nearly full.
  - **Bit depth**: 10 / 12 / 14-bit. **10-bit at every power-on.** 10-bit lossless FHD 25p needs about 26–30 MB/s;
    12 and 14-bit are faster than a typical SD card (the clip drops frames or stops). 12-bit is refused in 4K.
  - **Compression**: locked to **Lossless** (Canon's CRX encoder, bit-exact). Uncompressed RAW only lasted about
    2 s before the buffer filled.
  - **Buffer full**: *Stop clip* — the first dropped frame ends the clip, with no hole before it; *Skip frames* —
    keeps recording with holes (frame numbers and timestamps show them).
  - **Trigger**: *REC button*, *M-Fn button*, *Custom code*, *Menu only* (default). The RP's button codes are not yet
    confirmed: use *Key log* first.
  - **Custom code**: GUI event code of the button press (Trigger = Custom code), read from `ML/LOGS/KEYS.TXT`.
  - **Start/Stop**: starts a clip (the menu closes, about 3 s of set-up) or stops the running one. Works with any
    Trigger. Log in `ML/LOGS/RAWVnn.TXT`.
  - **Key log**: diagnostic, records every GUI event code for 20 s to `ML/LOGS/KEYS.TXT` (events still reach Canon).
- On screen while recording: elapsed time, buffer fill (red from 50 %) and write rate in MB/s.
- Editing software and MLV App cannot read lossless clips directly. To watch them, grade them and export them on a
  Windows PC, use the [CRX viewer](#crx-viewer-windows).

#### RAW rec test (RP)
Developer test of the RAW capture chain (fixed length, not a recorder): Duration, Crop, Format, Compression, Sync,
**CRX encode test** (one frame through Canon's encoder) and **Memory survey** (read-only). Logs in `ML/LOGS/`.

### Shoot menu

#### H burst (RP)
Speeds up Canon's **H (high-speed) continuous drive** with the default *electronic first curtain* shutter.
- **H burst rate**: *Canon* (One-Shot 5.0 fps, Servo 4.0 fps) or **5.5 fps** (Servo 4.5 fps requested).
  Measured: **5.5 fps in One-Shot** (+10 %); Servo stays around 4.1–4.3 fps (Canon's AF wait is the limit).
  RAM only, not saved: Canon again at every power-on. The *mechanical* shutter mode is not paced by this setting.
- **Canon state**: read-only view of Canon's shooting state (sequence, shutter mode, drive).
- **Burst log**: read-only, hold the shutter within 30 s; frame times and the measured rate go to `ML/LOGS/SBnn.TXT`.

### Debug menu

- **RAW probe (RP)**: read-only, logs Canon's raw LiveView stream and saves one raw frame to `ML/LOGS/RAWPnn`.
- **DAF probe (RP)**: read-only, 3 minutes, logs Canon's Dual Pixel AF mode in each LiveView mode to
  `ML/LOGS/DAFPnn.TXT` (research for Dual Pixel AF in 4K).

### Other changes
- **No menu flicker**: the ML menu is drawn under `BMP_LOCK` and the copy to the screen waits for a complete frame
  (the menu used to flicker, mostly when changing tabs).
- **Global Draw** is removed: no overlay (zebras, focus peaking, histogram) is ported yet.

### CRX viewer (Windows)

A PC program for the lossless RAW clips (`.MLV`) of this port, laid out like a video editor, in English or French.
**[Download CRX viewer 2](https://github.com/Shattxx/Magic-Lantern-for-EOS-RP/releases/tag/crx-viewer-2)** · [full guide](tools/crx-viewer/README.md)

- **Playback** with a timeline; preview computed by the graphics card (any brand with OpenGL 3.3), or by the processor.
- **Grading**: white balance, exposure, light, curve, HSL, toning, sharpening, `.cube` LUTs.
- **Clean-up**: dead and hot pixel removal, Intel Open Image Denoise noise reduction, Lensfun lens correction.
- **HDR merge** of clips recorded in RAW during Canon's HDR movie mode (50p → 25p, 2 EV more highlights).
- **Export**: H.264, H.265 10-bit or ProRes 422 HQ, in Rec.709 or Canon Log 3 / Cinema Gamut, up to 4K (enlarged).

Unzip it, install Python 3.10+ and run `py -m pip install PySide6 numpy`, then double-click `CRX-Viewer.bat`. FFmpeg is
needed for the export.

---

## Français

Portage personnel de Magic Lantern (base : magiclantern_simplified, branche `dev`) pour le Canon EOS RP en firmware
**1.7.0** uniquement.

> **Expérimental.** Testé sur un seul boîtier. Utilisation à vos risques. Si l'appareil se bloque, retirez la batterie.
> Rien n'est jamais écrit dans la mémoire flash de l'appareil : toutes les modifications du firmware Canon se font en
> RAM (pages ROM remappées en RAM) et disparaissent à l'extinction.

### Valeurs à chaque allumage

| Réglage | Valeur |
|---|---|
| Rec time limit | 4 h (appliqué 5 s après l'allumage) |
| RAW video | OFF |
| Profondeur RAW | 10-bit |
| Compression RAW | Lossless (verrouillée) |
| H burst rate | Canon (5,0 i/s) |

### Menu Movie

#### Rec time limit
Supprime la limite de 29:59 des vidéos MP4 de Canon.
- Choix : Canon (29:59), 1 min (test rapide), 45 min, 1 h, 1h30, 2 h, 3 h, 4 h.
- **4 h par défaut**, appliqué automatiquement 5 s après l'allumage. Un autre choix n'est pas sauvegardé : retour à
  4 h au prochain allumage.
- Fonctionne en modifiant en RAM deux constantes du firmware Canon (limite normale et limite haute cadence).

#### ALL-I (RP)
Apporte la compression **ALL-I** de l'EOS R à la vidéo MP4 Full HD (environ 88 Mbit/s en 25p, 178 Mbit/s en 50p).
- Choix : OFF / ON (sauvegardé).
- Choisissez **FHD IPB** dans le menu Canon, puis activez ALL-I (RP). Les menus Canon continuent d'afficher IPB ;
  l'ALL-I est rétabli à chaque fermeture des menus. Canon enregistre IPB à l'extinction.
- **Log video settings** : lecture seule, écrit les réglages vidéo et les événements ALL-I dans
  `ML/LOGS/ALLInn.TXT`.

#### RAW video (RP)
Enregistre de la **vidéo RAW** en fichiers MLV, compressée **sans perte** par l'encodeur CRX de Canon (le codec
lossless des CR3, identique au bit près). Les clips sont écrits dans `ML/Mddthhmm.MLV`.
- Choix : OFF / ON. **OFF à chaque allumage.** Mode vidéo, taille Canon **FHD 23,98 / 25 / 29,97p** ou **4K**.
- Quand c'est activé, le déclencheur lance et arrête l'enregistrement RAW, et l'enregistrement H.264 de Canon ne peut
  pas démarrer.
- Sous-menu :
  - **Framing** (FHD) : *1920x1080* — recadrage centré du flux RAW FHD de Canon (plus de marge pour la carte) ;
    *Open gate 2088x1180* — toute la lecture du capteur (2128x1180, les 40 colonnes noires sont marquées hors de la
    zone active). En 4K, l'image fait 3728x2008 (zone active 3608x2008, recadrage d'environ 1,73x).
  - **Keep frames** : garde 1 image sur N, une « rafale silencieuse » par la voie vidéo. *Auto* = toutes les images
    en FHD, 1 sur 4 en 4K (6,25 i/s de RAW 7,2 Mpx en 25p) ; *All* ; *1 of 2* à *1 of 5* ; *1 of 2 > 4* = 12,5 i/s
    qui repasse à 6,25 i/s quand la mémoire tampon est presque pleine.
  - **Bit depth** : 10 / 12 / 14 bits. **10 bits à chaque allumage.** Le FHD 25p 10 bits sans perte demande environ
    26–30 Mo/s ; le 12 et le 14 bits dépassent une carte SD courante (images perdues ou arrêt du clip). Le 12 bits
    est refusé en 4K.
  - **Compression** : verrouillée en **Lossless** (encodeur CRX de Canon, sans perte). Le RAW non compressé ne
    tenait qu'environ 2 s avant de remplir la mémoire tampon.
  - **Buffer full** : *Stop clip* — la première image perdue termine le clip, sans trou avant ; *Skip frames* —
    l'enregistrement continue avec des trous (visibles dans les numéros d'image et les horodatages).
  - **Trigger** : *REC button*, *M-Fn button*, *Custom code*, *Menu only* (par défaut). Les codes des boutons du RP ne
    sont pas encore confirmés : utilisez d'abord *Key log*.
  - **Custom code** : code d'événement de l'appui (Trigger = Custom code), à lire dans `ML/LOGS/KEYS.TXT`.
  - **Start/Stop** : lance un clip (le menu se ferme, environ 3 s de préparation) ou arrête celui en cours. Fonctionne
    quel que soit le Trigger. Journal dans `ML/LOGS/RAWVnn.TXT`.
  - **Key log** : diagnostic, enregistre tous les codes d'événements pendant 20 s dans `ML/LOGS/KEYS.TXT` (les
    événements arrivent toujours à Canon).
- À l'écran pendant l'enregistrement : durée, remplissage de la mémoire tampon (rouge dès 50 %) et débit d'écriture en Mo/s.
- Les logiciels de montage et MLV App ne lisent pas directement les clips lossless. Pour les regarder, les étalonner
  et les exporter sur un PC Windows, utilisez le [lecteur CRX](#lecteur-crx-windows).

#### RAW rec test (RP)
Test développeur de la chaîne de capture RAW (durée fixe, ce n'est pas un enregistreur) : Duration, Crop, Format,
Compression, Sync, **CRX encode test** (une image passée dans l'encodeur Canon) et **Memory survey** (lecture seule).
Journaux dans `ML/LOGS/`.

### Menu Shoot

#### H burst (RP)
Accélère la **rafale H (rapide)** de Canon avec l'obturateur par défaut, *1er rideau électronique*.
- **H burst rate** : *Canon* (One-Shot 5,0 i/s, Servo 4,0 i/s) ou **5,5 i/s** (Servo : 4,5 i/s demandés).
  Mesuré : **5,5 i/s en One-Shot** (+10 %) ; le Servo reste vers 4,1–4,3 i/s (l'attente de l'AF Canon limite).
  En RAM seulement, non sauvegardé : retour aux valeurs Canon à chaque allumage. L'obturateur *mécanique* n'est pas
  cadencé par ce réglage.
- **Canon state** : affichage en lecture seule de l'état de prise de vue Canon (séquence, mode d'obturation, rafale).
- **Burst log** : lecture seule, maintenez le déclencheur dans les 30 s ; les temps entre images et la cadence mesurée
  vont dans `ML/LOGS/SBnn.TXT`.

### Menu Debug

- **RAW probe (RP)** : lecture seule, journalise le flux RAW de la visée de Canon et enregistre une image RAW dans
  `ML/LOGS/RAWPnn`.
- **DAF probe (RP)** : lecture seule, 3 minutes, journalise le mode d'AF Dual Pixel de Canon dans chaque mode de visée,
  dans `ML/LOGS/DAFPnn.TXT` (recherche pour l'AF Dual Pixel en 4K).

### Autres changements
- **Menu sans clignotement** : le menu ML est dessiné sous `BMP_LOCK` et la copie vers l'écran attend une image
  complète (le menu clignotait, surtout au changement d'onglet).
- **Global Draw** est retiré : aucun affichage (zébras, focus peaking, histogramme) n'est encore porté.

### Lecteur CRX (Windows)

Un programme PC pour les clips RAW lossless (`.MLV`) de ce portage, disposé comme un logiciel de montage, en français ou
en anglais. **[Télécharger le lecteur CRX 2](https://github.com/Shattxx/Magic-Lantern-for-EOS-RP/releases/tag/crx-viewer-2)** · [notice complète](tools/crx-viewer/README.md#français)

- **Lecture** avec timeline ; aperçu calculé par la carte graphique (toute marque avec OpenGL 3.3) ou par le processeur.
- **Étalonnage** : balance des blancs, exposition, lumière, courbe, HSL, virage, netteté, LUT `.cube`.
- **Nettoyage** : pixels morts et chauds, réduction du bruit Intel Open Image Denoise, correction optique Lensfun.
- **Fusion HDR** des clips filmés en RAW pendant le mode HDR movie de Canon (50p → 25p, 2 EV de hautes lumières en plus).
- **Export** : H.264, H.265 10 bits ou ProRes 422 HQ, en Rec.709 ou Canon Log 3 / Cinema Gamut, jusqu'en 4K (par
  agrandissement).

Décompressez-le, installez Python 3.10+ et lancez `py -m pip install PySide6 numpy`, puis double-cliquez sur
`CRX-Viewer.bat`. FFmpeg est nécessaire pour l'export.

---

## Build / Compilation

```
cd platform/RP.170
make
```

Output / Résultat : `build/autoexec.bin` (card root / racine de la carte) and/et `build/RP_170.sym`
(`ML/modules/`). The card must be bootable (`EOS_DEVELOP` / `BOOTDISK` flags) and the camera's boot flag enabled, as
for the other DIGIC 8 cameras. / La carte doit être démarrable (drapeaux `EOS_DEVELOP` / `BOOTDISK`) et le boot flag
activé sur l'appareil, comme pour les autres appareils DIGIC 8.

### Changes outside `platform/RP.170` / Modifications hors de `platform/RP.170`

- `platform/Makefile`: adds / ajoute `RP.170`.
- `src/fw-signature.h`: firmware 1.7.0 signature / signature du firmware 1.7.0.
- `src/gui.c`: weak hook / point d'entrée faible `handle_gui_event_early()` (RAW video trigger / déclencheur RAW).
- `src/menu.c`, `src/bmp.c`: menu redraw under / redessin du menu sous `BMP_LOCK` (no flicker / sans clignotement).
- `tools/crx-viewer/`: CRX MLV viewer for Windows (Python) / lecteur CRX MLV pour Windows (Python).

### Canon files / Fichiers Canon

No Canon file (firmware, ROM dump) is included or needed to build. / Aucun fichier Canon (firmware, dump ROM) n'est
inclus ni nécessaire pour compiler.
