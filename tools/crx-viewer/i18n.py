"""Interface language of the CRX viewer (French source strings, translated on demand).

The language is, in order: the ``CRX_LANG`` environment variable (``fr`` or ``en``),
the choice saved from the viewer, then the Windows display language. French is used
for a French system, English for every other one. To add a language, add a table to
``TRANSLATIONS`` keyed by the French text and a name to ``LANGUAGES``.
"""

import json
import locale
import os
from pathlib import Path

LANGUAGES = {"fr": "Français", "en": "English"}
DEFAULT_LANGUAGE = "en"


def settings_path():
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "CRX-Viewer" / "settings.json"


def load_setting(name, default=None):
    try:
        return json.loads(settings_path().read_text(encoding="utf-8")).get(name, default)
    except (OSError, ValueError, AttributeError):
        return default


def save_setting(name, value):
    """Remember a choice for the next starts of the viewer."""
    path = settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[name] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _saved_language():
    return load_setting("language")


def save_language(code):
    save_setting("language", code)


def _system_language():
    if os.name == "nt":
        try:
            import ctypes

            langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return "fr" if langid & 0x3FF == 0x0C else "en"
        except (AttributeError, OSError):
            pass
    name = (locale.getlocale()[0] or os.environ.get("LANG") or "").lower()
    return "fr" if name.startswith(("fr", "french")) else "en"


def detect_language():
    for candidate in (os.environ.get("CRX_LANG", "").strip().lower()[:2], _saved_language()):
        if candidate in LANGUAGES:
            return candidate
    return _system_language()


_language = detect_language()


def language():
    return _language


def set_language(code):
    """Switch the language of the strings produced from now on (tests, tools)."""
    global _language
    if code not in LANGUAGES:
        raise ValueError(f"unknown language: {code}")
    _language = code


def tr(text, **values):
    """Translate a French source string, then fill its {placeholders}."""
    if _language != "fr":
        text = TRANSLATIONS.get(_language, {}).get(text, text)
    return text.format(**values) if values else text


TRANSLATIONS = {
    "en": {
        "Aperçu calculé par la carte graphique": "Preview on the graphics card",
        "Aperçu en pleine résolution ({device}) — le clip original n’est pas modifié.":
            "Full-resolution preview ({device}) — the original clip is not modified.",
        "OpenGL 3.3 indisponible : l’aperçu reste calculé par le processeur.":
            "OpenGL 3.3 is not available: the preview stays on the processor.",
        "La carte graphique ne répond plus : l’aperçu repasse sur le processeur. {error}":
            "The graphics card stopped responding: the preview is back on the processor. {error}",
        "Préparer les images en arrière-plan": "Prepare frames in the background",
        "Trait vert : images déjà prêtes en mémoire, lues à pleine vitesse.":
            "Green line: frames ready in memory, played at full speed.",
        "Double-clic : revenir à la valeur d’origine": "Double-click: back to the default value",
        "Rendu": "Rendering",
        "Balance des blancs": "White balance",
        "Lumière": "Light",
        "Intensité des couleurs": "Colour intensity",
        "Réduction du bruit": "Noise reduction",
        "Méthode :": "Method:",
        "Netteté et clarté": "Sharpness and clarity",
        "Appareil et objectif": "Camera and lens",
        "Correction optique": "Lens correction",
        "Base de profils Lensfun": "Lensfun profile database",
        "Fichier": "File",
        "Ouvrir un clip…": "Open clip…",
        "Enregistrer l’image affichée…": "Save displayed frame…",
        "Quitter": "Quit",
        "Lecture": "Playback",
        "Lecture / pause": "Play / pause",
        "Image précédente": "Previous frame",
        "Image suivante": "Next frame",
        "Début du clip": "Start of clip",
        "Fin du clip": "End of clip",
        "Charger une LUT…": "Load a LUT…",
        "Retirer la LUT": "Remove LUT",
        "Affichage": "View",
        "Plein écran": "Full screen",
        "Préférences": "Preferences",
        "Informations": "Information",
        "Traitement du RAW": "RAW processing",
        "Charger…": "Load…",
        "Format vidéo": "Video format",
        "Taille de l’image": "Frame size",
        "Vidéo exportée :": "Exported video:",
        "Position (heures:minutes:secondes:images)": "Position (hours:minutes:seconds:frames)",
        "Durée du clip": "Clip duration",
        "{width}×{height} · {fps:g} images/s": "{width}×{height} · {fps:g} fps",
        "Clip": "Clip",
        "Objectif": "Lens",
        "Export": "Export",
        "Page Clip": "Clip page",
        "Page Couleur": "Colour page",
        "Page Objectif": "Lens page",
        "Page Export": "Export page",
        "Fichier :": "File:",
        "Format :": "Format:",
        "Durée :": "Duration:",
        "Objectif :": "Lens:",
        "Prise de vue :": "Shooting:",
        "{duration} ({count} images)": "{duration} ({count} frames)",
        "Température (K)": "Temperature (K)",
        "Teinte vert / magenta": "Tint green / magenta",
        "Intensité": "Strength",
        "Clarté": "Clarity",
        # Colours of the HSL tab
        "Rouge": "Red",
        "Jaune": "Yellow",
        "Vert": "Green",
        "Cyan": "Cyan",
        "Bleu": "Blue",
        "Magenta": "Magenta",
        # .cube LUT files
        "{keyword} invalide à la ligne {line}.": "Invalid {keyword} on line {line}.",
        "La taille de LUT 1D doit être comprise entre 2 et 65536.":
            "The 1D LUT size must be between 2 and 65536.",
        "La taille de la LUT 3D doit être comprise entre 2 et 129.":
            "The 3D LUT size must be between 2 and 129.",
        "Valeurs LUT invalides à la ligne {line}.": "Invalid LUT values on line {line}.",
        "Valeur non numérique à la ligne {line}.": "Non-numeric value on line {line}.",
        "Le fichier doit contenir exactement une directive LUT_1D_SIZE ou LUT_3D_SIZE.":
            "The file must contain exactly one LUT_1D_SIZE or LUT_3D_SIZE line.",
        "La LUT annonce {expected} couleurs mais en contient {count}.":
            "The LUT declares {expected} colours but contains {count}.",
        "DOMAIN_MAX doit être supérieur à DOMAIN_MIN.":
            "DOMAIN_MAX must be greater than DOMAIN_MIN.",
        # MLV / CRX reading
        "Image {n} : taille décodée incompatible avec RAWI.":
            "Frame {n}: decoded size does not match RAWI.",
        "Bloc MLV invalide à l’octet {offset} (taille {size}).":
            "Invalid MLV block at byte {offset} (size {size}).",
        "Ouvre le fichier principal .MLV, pas une partie .M00.":
            "Open the main .MLV file, not an .M00 part.",
        "Le fichier est vide : {path}": "The file is empty: {path}",
        "En-tête MLVI trop court.": "MLVI header too short.",
        "Bloc RAWI trop court.": "RAWI block too short.",
        "Bloc VIDF trop court.": "VIDF block too short.",
        "VIDF {number} : espace d’image invalide.": "VIDF {number}: invalid frame space.",
        "Ce MLV n’est pas marqué CRX lossless (classe vidéo 0x1000 absente).":
            "This MLV is not marked as CRX lossless (video class 0x1000 missing).",
        "Métadonnées RAWI manquantes ou invalides.": "Missing or invalid RAWI metadata.",
        "Aucune image VIDF trouvée dans le clip.": "No VIDF frame found in the clip.",
        "Image {number} : enregistrement CRXV tronqué.": "Frame {number}: truncated CRXV record.",
        "Image {number} : en-tête CRXV invalide.": "Frame {number}: invalid CRXV header.",
        "Image {number} : en-tête CMP1 tronqué.": "Frame {number}: truncated CMP1 header.",
        "Image {number} : données CRX tronquées.": "Frame {number}: truncated CRX data.",
        "Image {number} : données CRX absentes.": "Frame {number}: no CRX data.",
        "Décodeur introuvable : {path}": "Decoder not found: {path}",
        "CRX n’a pas décodé l’image {number} : {detail}":
            "CRX could not decode frame {number}: {detail}",
        "Réponse inattendue du décodeur CRX : {output}":
            "Unexpected answer from the CRX decoder: {output}",
        "Image décodée incomplète : {size} octets, {expected} attendus ({width}x{height}).":
            "Incomplete decoded frame: {size} bytes, {expected} expected ({width}x{height}).",
        # White balance picker
        "Image RAW invalide pour la pipette WB.": "Invalid RAW frame for the WB picker.",
        "Image trop petite pour échantillonner la balance des blancs.":
            "Frame too small to sample the white balance.",
        "Zone saturée : choisis une zone neutre moins claire.":
            "Clipped area: pick a darker neutral area.",
        "Échantillon trop sombre pour calculer la balance des blancs.":
            "Sample too dark to compute the white balance.",
        # FFmpeg / NVENC
        "{driver} ou plus récent": "{driver} or newer",
        "plus récent": "newer",
        "Le pilote NVIDIA installé est trop ancien pour l’encodeur NVENC de ce FFmpeg "
        "(pilote {needed} requis). Mettre à jour le pilote NVIDIA, utiliser une version "
        "plus ancienne de FFmpeg, ou choisir l’encodeur CPU ou Intel Quick Sync.\n\n":
            "The installed NVIDIA driver is too old for the NVENC encoder of this FFmpeg "
            "(driver {needed} required). Update the NVIDIA driver, use an older FFmpeg, "
            "or choose the CPU or Intel Quick Sync encoder.\n\n",
        # Grade panel
        "Exposition (EV)": "Exposure (EV)",
        "Contraste": "Contrast",
        "Hautes lumières": "Highlights",
        "Ombres": "Shadows",
        "Blancs": "Whites",
        "Noirs": "Blacks",
        "Saturation": "Saturation",
        "Vibrance": "Vibrance",
        "Pipette balance des blancs": "White balance picker",
        "Base": "Basic",
        "Open Image Denoise (IA)": "Open Image Denoise (AI)",
        "Filtre simple": "Simple filter",
        "Rapide": "Fast",
        "Équilibrée": "Balanced",
        "Haute": "High",
        "Qualité Open Image Denoise à l'export (l'aperçu utilise toujours Rapide). "
        "Sur GPU NVIDIA, une image 4K prend environ 0,1 s en Rapide, 0,13 s en "
        "Équilibrée et 0,7 s en Haute.":
            "Open Image Denoise quality for export (the preview always uses Fast). "
            "On an NVIDIA GPU a 4K frame takes about 0.1 s in Fast, 0.13 s in "
            "Balanced and 0.7 s in High.",
        "Qualité à l'export :": "Export quality:",
        "Netteté": "Sharpening",
        "Détails": "Detail",
        "Courbe de tonalité — cliquer pour ajouter, déplacer pour régler, "
        "double-cliquer un point pour le supprimer.":
            "Tone curve — click to add a point, drag to adjust, double-click a point "
            "to remove it.",
        "Réinitialiser la courbe": "Reset curve",
        "Courbe": "Curve",
        "HSL ciblé — teinte, saturation et luminance": "Targeted HSL — hue, saturation and luminance",
        "Couleur": "Colour",
        "Teinte °": "Hue °",
        "Saturation %": "Saturation %",
        "Luminance %": "Luminance %",
        "Virage couleur": "Colour toning",
        "Choisir la teinte des ombres…": "Choose the shadow colour…",
        "Intensité ombres": "Shadow strength",
        "Choisir la teinte des lumières…": "Choose the highlight colour…",
        "Intensité lumières": "Highlight strength",
        "HSL / Virage": "HSL / Toning",
        "Réinitialiser tous les réglages": "Reset all settings",
        # Lens correction panel
        "Aucun clip": "No clip",
        "Appareil :": "Camera:",
        "Afficher aussi les objectifs non compatibles (adaptateurs)":
            "Also show lenses for other mounts (adapters)",
        "Profil objectif :": "Lens profile:",
        "Focale :": "Focal length:",
        "Ouverture :": "Aperture:",
        "∞ / inconnue": "∞ / unknown",
        "Mise au point :": "Focus distance:",
        "Activer la correction optique": "Enable lens correction",
        "Distorsion géométrique": "Geometric distortion",
        "Vignettage": "Vignetting",
        "Aberration chromatique latérale": "Lateral chromatic aberration",
        "Choisis un profil pour voir les corrections disponibles.":
            "Choose a profile to see the available corrections.",
        "Base Lensfun non installée.": "Lensfun database not installed.",
        "Télécharger / remplacer la base Lensfun": "Download / replace the Lensfun database",
        "Base Lensfun prête : {count} profils d’objectifs.":
            "Lensfun database ready: {count} lens profiles.",
        "Base Lensfun inutilisable : {message}": "Lensfun database unusable: {message}",
        "Téléchargement et vérification de la base Lensfun…":
            "Downloading and checking the Lensfun database…",
        "mise au point {distance:g} mm": "focus {distance:g} mm",
        "Métadonnées objectif absentes": "No lens metadata",
        "Choisir / détecter l’appareil…": "Choose / detect the camera…",
        "Choisir un profil Lensfun…": "Choose a Lensfun profile…",
        "Aucun profil automatique correspondant ; choisis-en un dans la liste.":
            "No matching profile found automatically; choose one from the list.",
        "distorsion": "distortion",
        "vignettage": "vignetting",
        "aberration chromatique": "chromatic aberration",
        "Corrections disponibles : {names}.": "Available corrections: {names}.",
        "Aucun modèle pris en charge dans ce profil "
        "(distorsion PTLens/Poly3/Poly5, vignettage PA, TCA linéaire/Poly3).":
            "No supported model in this profile "
            "(distortion PTLens/Poly3/Poly5, vignetting PA, TCA linear/Poly3).",
        "Aucun fichier XML Lensfun trouvé dans {folder}.": "No Lensfun XML file found in {folder}.",
        "Fichier Lensfun trop volumineux : {name}.": "Lensfun file too large: {name}.",
        "XML Lensfun invalide : {name}.": "Invalid Lensfun XML: {name}.",
        "Fichier Lensfun invalide : {name}.": "Invalid Lensfun file: {name}.",
        "La base Lensfun ne contient aucun profil exploitable.":
            "The Lensfun database contains no usable profile.",
        "Une ressource Lensfun dépasse la taille maximale autorisée.":
            "A Lensfun resource exceeds the maximum allowed size.",
        "La liste distante de la base Lensfun est invalide.":
            "The remote Lensfun file list is invalid.",
        "Taille totale de la base Lensfun inattendue.": "Unexpected total size of the Lensfun database.",
        "Taille invalide pour le fichier Lensfun {name}.": "Invalid size for Lensfun file {name}.",
        "URL inattendue pour le fichier Lensfun {name}.": "Unexpected URL for Lensfun file {name}.",
        "Vérification d’intégrité échouée pour {name}.": "Integrity check failed for {name}.",
        # Open Image Denoise
        "Open Image Denoise introuvable : place le dossier oidn-…windows dans outils/crx.":
            "Open Image Denoise not found: put the oidn-…windows folder next to the viewer.",
        "OIDN erreur {code} : {text}": "OIDN error {code}: {text}",
        "{kind} : indisponible": "{kind}: unavailable",
        "Aucun périphérique OIDN utilisable ({details}).": "No usable OIDN device ({details}).",
        "OIDN : mémoire insuffisante.": "OIDN: out of memory.",
        "Open Image Denoise indisponible, le filtre simple le remplace. {error}":
            "Open Image Denoise unavailable, the simple filter replaces it. {error}",
        "Open Image Denoise prêt sur : {device}.": "Open Image Denoise ready on: {device}.",
        # Main window
        "Lecteur CRX MLV — EOS RP": "CRX MLV viewer — EOS RP",
        "LUT : ": "LUT: ",
        "Aucune": "None",
        "Retirer": "Remove",
        "Corriger les pixels morts/chauds": "Fix dead/hot pixels",
        "Remplace les photosites que le boîtier met à zéro (carte des pixels "
        "défectueux du capteur) et les pixels chauds fixes du clip.":
            "Replaces the photosites the camera sets to zero (the sensor's defect map) "
            "and the fixed hot pixels of the clip.",
        "Fusion HDR": "HDR merge",
        "Clip filmé en RAW pendant le mode HDR movie : assemble chaque image normale "
        "avec l’image sous-exposée qui la suit. La vidéo a deux fois moins d’images "
        "(25p pour un capteur à 50 images/s).":
            "Clip recorded in RAW during the HDR movie mode: merges each normal frame with "
            "the under-exposed frame after it. The video has half as many frames (25p for a "
            "sensor running at 50 fps).",
        "Rec.709 (couleurs calibrées RP)": "Rec.709 (calibrated RP colours)",
        "Codec : ": "Codec: ",
        "Taille : ": "Size: ",
        "Du clip": "Same as clip",
        "Netteté 4K : ": "4K sharpness: ",
        "4K : vidéo agrandie à 3840 pixels de large, la hauteur suit le format du clip "
        "(1920x800 donne 3840x1600). Utile pour YouTube ou un montage 4K ; "
        "l’agrandissement n’ajoute pas de détail réel.":
            "4K: video enlarged to 3840 pixels wide, the height follows the clip "
            "(1920x800 gives 3840x1600). Useful for YouTube or a 4K edit; "
            "enlarging adds no real detail.",
        "Netteté ajoutée après l’agrandissement en 4K ; 0 pour aucune. "
        "Elle n’apparaît pas dans l’aperçu.":
            "Sharpness added after enlarging to 4K; 0 for none. "
            "Not shown in the preview.",
        "Encodeur : ": "Encoder: ",
        "Exporter la vidéo…": "Export video…",
        "Quitter le plein écran": "Leave full screen",
        "Choisir ffmpeg.exe…": "Choose ffmpeg.exe…",
        "FFmpeg non configuré": "FFmpeg not configured",
        "Langue": "Language",
        "La langue choisie s’appliquera au prochain démarrage du lecteur.":
            "The chosen language will apply the next time the viewer starts.",
        "Aucun clip ouvert": "No clip open",
        "Ouvre un clip MLV CRX pour afficher une image.": "Open a CRX MLV clip to show a frame.",
        "Prêt — raccourcis : ← / →, espace, Ctrl+O": "Ready — shortcuts: ← / →, space, Ctrl+O",
        "Ouvrir un clip CRX MLV": "Open a CRX MLV clip",
        "Clips MLV (*.MLV);;Tous les fichiers (*)": "MLV clips (*.MLV);;All files (*)",
        "Export en cours": "Export running",
        "Attends la fin de l’export avant d’ouvrir un autre clip.":
            "Wait for the export to finish before opening another clip.",
        "Impossible d’ouvrir le clip": "Cannot open the clip",
        "Décodage de l’image {n}/{total}…": "Decoding frame {n}/{total}…",
        "Base Lensfun installée : {count} profils.": "Lensfun database installed: {count} profiles.",
        "Téléchargement Lensfun impossible": "Lensfun download failed",
        "Charger une LUT": "Load a LUT",
        "LUT .cube (*.cube);;Tous les fichiers (*)": ".cube LUT (*.cube);;All files (*)",
        "LUT invalide": "Invalid LUT",
        "LUT chargée : {name}": "LUT loaded: {name}",
        "LUT retirée.": "LUT removed.",
        "Décoder une image avant d’utiliser la pipette WB.":
            "Decode a frame before using the WB picker.",
        "Clique sur une zone neutre de l’image pour régler la balance des blancs.":
            "Click a neutral area of the frame to set the white balance.",
        "Image RAW indisponible pour la pipette WB.": "RAW frame unavailable for the WB picker.",
        "Clique dans l’image affichée.": "Click inside the displayed frame.",
        "Balance des blancs estimée : {temperature:.0f} K, teinte {tint:.0f}.":
            "Estimated white balance: {temperature:.0f} K, tint {tint:.0f}.",
        " Limite du réglage atteinte : correction partielle.":
            " Setting limit reached: partial correction.",
        "Sélectionner ffmpeg.exe": "Select ffmpeg.exe",
        "FFmpeg (ffmpeg.exe);;Programmes (*.exe)": "FFmpeg (ffmpeg.exe);;Programs (*.exe)",
        "Ouvre d’abord un clip MLV CRX.": "Open a CRX MLV clip first.",
        "FFmpeg introuvable": "FFmpeg not found",
        "Sélectionne le fichier ffmpeg.exe pour continuer.": "Select ffmpeg.exe to continue.",
        "Exporter la vidéo": "Export the video",
        "Vidéo MP4 (*.mp4)": "MP4 video (*.mp4)",
        "Annuler l’export": "Cancel export",
        "Préparation de l’export…": "Preparing the export…",
        "Annulation…": "Cancelling…",
        "Annulation de l’export…": "Cancelling the export…",
        "Impossible d’interroger FFmpeg : {error}": "Cannot query FFmpeg: {error}",
        "Cette version de FFmpeg ne contient pas l’encodeur {encoder}.":
            "This FFmpeg build does not include the {encoder} encoder.",
        "FFmpeg a échoué ({code}) : {detail}": "FFmpeg failed ({code}): {detail}",
        "Export annulé, mais impossible de supprimer le fichier temporaire {path} : {error}":
            "Export cancelled, but the temporary file {path} could not be deleted: {error}",
        "{message}\nNettoyage du fichier temporaire : {error}":
            "{message}\nTemporary file clean-up: {error}",
        "Export terminé, mais nettoyage impossible : {error}":
            "Export finished, but clean-up failed: {error}",
        "L’export s’est interrompu sans résultat.": "The export stopped without a result.",
        "Export : image {n}/{total} décodée et encodée…": "Export: frame {n}/{total} decoded and encoded…",
        "Export terminé : {path}": "Export finished: {path}",
        "Export annulé ; fichier partiel supprimé.": "Export cancelled; partial file deleted.",
        "Échec de l’export.": "Export failed.",
        "Export vidéo impossible": "Video export failed",
        "Image {n}/{total} · n° {number} · {seconds:.3f} s · {width}×{height} · {bits} bits · "
        "CRX {crx_ms:.1f} ms":
            "Frame {n}/{total} · no. {number} · {seconds:.3f} s · {width}×{height} · {bits} bits · "
            "CRX {crx_ms:.1f} ms",
        "Aperçu rapide demi-résolution — le clip original n’est pas modifié.":
            "Fast half-resolution preview — the original clip is not modified.",
        "Erreur de décodage à l’image {n}.": "Decoding error at frame {n}.",
        "Erreur CRX": "CRX error",
        "Aperçu": "Preview",
        "Aucune image à enregistrer.": "No frame to save.",
        "Enregistrer l’aperçu": "Save preview",
        "Image PNG (*.png)": "PNG image (*.png)",
        "Enregistrement impossible": "Cannot save",
        "Aperçu PNG enregistré : {path}": "PNG preview saved: {path}",
        "Attends la fin de l’export avant de fermer l’application.":
            "Wait for the export to finish before closing the viewer.",
        "Canon Log 3": "Canon Log 3",
        "Une courbe log en 8 bits fait apparaître des cassures dans les dégradés "
        "à l’étalonnage. Choisis H.265 10 bits ou ProRes 422 HQ.":
            "An 8-bit log curve shows banding in gradients once graded. "
            "Choose H.265 10-bit or ProRes 422 HQ.",
        "Vidéo QuickTime (*.mov)": "QuickTime video (*.mov)",
        "ProRes 422 HQ (.mov) est le plus confortable à étalonner dans DaVinci "
        "Resolve ; il est toujours encodé par le processeur.":
            "ProRes 422 HQ (.mov) is the easiest to grade in DaVinci Resolve; "
            "it is always encoded on the CPU.",
        "Rec.709 (image finie)": "Rec.709 (finished image)",
        "Canon Log 3 · Cinema Gamut": "Canon Log 3 · Cinema Gamut",
        "Profil de sortie :": "Output profile:",
        "Canon Log 3 : image plate qui garde toute la dynamique du RAW, à étalonner "
        "ensuite (DaVinci Resolve : Canon Cinema Gamut / Canon Log 3, ou LUT Canon). "
        "Seuls l’exposition, la balance des blancs, la réduction du bruit, la netteté "
        "et la correction optique s’appliquent ; la LUT chargée est ignorée.":
            "Canon Log 3: a flat image that keeps the whole RAW dynamic range, to be graded "
            "afterwards (DaVinci Resolve: Canon Cinema Gamut / Canon Log 3, or a Canon LUT). "
            "Only exposure, white balance, noise reduction, sharpening and lens correction "
            "apply; the loaded LUT is ignored.",
    },
}
