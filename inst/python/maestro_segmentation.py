"""
maestro_segmentation.py
Decodeur de segmentation dense sur les tokens MAESTRO.

Strategie : le backbone MAESTRO (gele) produit des tokens spatiaux, fusionnes
entre modalites par encoder_inter. Un decodeur convolutionnel upsample les
tokens aerial en carte de classes a 0.2m.

Les grilles de tokens sont deduites des entrees (16x16 pour 256 px,
32x32 pour les patches FLAIR-HUB de 512 px). Celles des autres modalites sont
interpolees sur la grille aerial et ajoutees avant le decodeur.
"""

import torch
import torch.nn as nn
import torch.nn.functional as F
import numpy as np
from pathlib import Path

from maestro_inference import cote_grille, _contrat, _preparer_inputs


# Classes NDP0 (10 classes)
CLASSES_NDP0 = [
    "Chene",           # 0
    "Hetre",           # 1
    "Chataignier",     # 2
    "Pin",             # 3
    "Epicea/Sapin",    # 4
    "Douglas",         # 5
    "Meleze",          # 6
    "Peuplier",        # 7
    "Feuillus divers", # 8
    "Non-foret",       # 9
]

class SegmentationDecoder(nn.Module):
    """Decodeur convolutionnel pour segmentation dense a partir des tokens MAESTRO.

    Prend les tokens aerial du backbone MAESTRO et les decode progressivement
    en carte de segmentation de `target_size` pixels.
    """

    def __init__(self, embed_dim=768, n_classes=10, target_size=250):
        super().__init__()
        self.embed_dim = embed_dim
        self.n_classes = n_classes
        self.target_size = target_size

        # Projection des tokens (fusion multi-modale)
        self.token_proj = nn.Sequential(
            nn.LayerNorm(embed_dim),
            nn.Linear(embed_dim, embed_dim),
            nn.GELU(),
        )

        # Decodeur par upsampling progressif
        # Quatre etages x2, puis ajustement a la taille cible
        self.decoder = nn.Sequential(
            # Stage 1
            nn.ConvTranspose2d(embed_dim, 384, kernel_size=4, stride=2, padding=1),
            nn.BatchNorm2d(384),
            nn.GELU(),

            # Stage 2
            nn.ConvTranspose2d(384, 192, kernel_size=4, stride=2, padding=1),
            nn.BatchNorm2d(192),
            nn.GELU(),

            # Stage 3
            nn.ConvTranspose2d(192, 96, kernel_size=5, stride=2, padding=1),
            nn.BatchNorm2d(96),
            nn.GELU(),

            # Stage 4
            nn.ConvTranspose2d(96, 48, kernel_size=4, stride=2, padding=1),
            nn.BatchNorm2d(48),
            nn.GELU(),
        )

        # Tete de classification pixel
        self.head = nn.Sequential(
            nn.Conv2d(48, 48, kernel_size=3, padding=1),
            nn.BatchNorm2d(48),
            nn.GELU(),
            nn.Conv2d(48, n_classes, kernel_size=1),
        )

    def forward(self, tokens_aerial, tokens_extra=None, target_size=None):
        """
        Args:
            tokens_aerial: (B, N, D) tokens aerial apres encoder_inter
            tokens_extra: dict optionnel de tokens supplementaires
                          {"dem": (B, N_dem, D), "s2": (B, N_s2, D), ...}
            target_size: cote de la sortie en pixels (defaut: self.target_size)

        Returns:
            logits: (B, n_classes, target_size, target_size)
        """
        B, N, D = tokens_aerial.shape

        # Reshape tokens aerial en feature map 2D
        h = w = cote_grille(tokens_aerial)
        feat = self.token_proj(tokens_aerial)
        feat = feat.reshape(B, h, w, D).permute(0, 3, 1, 2)  # (B, D, h, w)

        # Fusionner les tokens des autres modalites par interpolation
        if tokens_extra is not None:
            for mod_name, mod_tokens in tokens_extra.items():
                mh = mw = cote_grille(mod_tokens)
                mt = mod_tokens.reshape(B, mh, mw, D).permute(0, 3, 1, 2)  # (B, D, mh, mw)
                # Interpoler a la taille de la feature map aerial
                mt = F.interpolate(mt, size=(h, w), mode="bilinear",
                                   align_corners=False)
                feat = feat + mt  # Addition residuelle

        # Decoder upsampling
        x = self.decoder(feat)

        # Ajuster a la taille cible exacte (gestion des arrondis ConvTranspose)
        cible = target_size or self.target_size
        if x.shape[2] != cible or x.shape[3] != cible:
            x = F.interpolate(x, size=(cible, cible),
                              mode="bilinear", align_corners=False)

        # Classification pixel
        logits = self.head(x)
        return logits


class MAESTROSegmenter(nn.Module):
    """Modele complet : backbone MAESTRO (gele) + decodeur de segmentation.

    Le backbone produit les tokens multi-modaux. Le decodeur les transforme
    en carte de segmentation a 0.2m.
    """

    def __init__(self, backbone, decoder, freeze_backbone=True):
        super().__init__()
        self.backbone = backbone
        self.decoder = decoder

        if freeze_backbone:
            for param in self.backbone.parameters():
                param.requires_grad = False
            self.backbone.eval()

    def forward(self, inputs, target_size=None):
        """
        Args:
            inputs: dict[str, Tensor] des modalites
                    {"aerial": (B,4,256,256), "dem": (B,2,256,256), ...}
            target_size: cote de la sortie en pixels

        Returns:
            logits: (B, n_classes, target_size, target_size)
        """
        # Passer dans le backbone (gele)
        with torch.no_grad():
            fused_by_mod = self.backbone.model.tokens_par_modalite(inputs)

        # Decoder : tokens aerial + tokens extra
        tokens_aerial = fused_by_mod.get("aerial")
        if tokens_aerial is None:
            raise ValueError("Modalite 'aerial' requise pour la segmentation")

        tokens_extra = {k: v for k, v in fused_by_mod.items() if k != "aerial"}

        logits = self.decoder(tokens_aerial, tokens_extra, target_size)
        return logits

    def train(self, mode=True):
        """Override: le backbone reste toujours en eval."""
        super().train(mode)
        self.backbone.eval()
        return self


# ---------------------------------------------------------------------------
# Fonctions utilitaires
# ---------------------------------------------------------------------------

def creer_segmenter(backbone, n_classes=10, embed_dim=768, target_size=250,
                    freeze_backbone=True):
    """Cree un MAESTROSegmenter a partir d'un backbone charge.

    Args:
        backbone: MAESTROClassifier charge (depuis charger_modele())
        n_classes: Nombre de classes (10 pour NDP0)
        embed_dim: Dimension des tokens (768 pour MAESTRO medium)
        target_size: Taille de sortie en pixels (250)
        freeze_backbone: Geler le backbone (defaut: True)

    Returns:
        MAESTROSegmenter
    """
    decoder = SegmentationDecoder(
        embed_dim=embed_dim,
        n_classes=n_classes,
        target_size=target_size,
    )
    segmenter = MAESTROSegmenter(backbone, decoder, freeze_backbone)

    n_params_decoder = sum(p.numel() for p in decoder.parameters())
    n_params_backbone = sum(p.numel() for p in backbone.parameters())
    print("  Segmenter cree:")
    print("    Backbone: %s parametres (gele=%s)" % (
        format(n_params_backbone, ","), freeze_backbone))
    print("    Decodeur: %s parametres (entrainable)" % format(n_params_decoder, ","))
    print("    Classes: %d (%s)" % (n_classes, ", ".join(CLASSES_NDP0[:n_classes])))
    print("    Sortie: %dx%d pixels" % (target_size, target_size))

    return segmenter


def predire_segmentation(segmenter, inputs, device="cpu"):
    """Predit la carte de segmentation pour un batch.

    Args:
        segmenter: MAESTROSegmenter
        inputs: dict[str, Tensor] ou dict[str, ndarray]
        device: 'cpu' ou 'cuda'

    Returns:
        dict avec 'classes' (ndarray H,W int), 'probas' (ndarray C,H,W float)
    """
    device = torch.device(device)
    inputs = _preparer_inputs(inputs, device, _contrat(segmenter.backbone))

    segmenter.eval()
    with torch.no_grad():
        logits = segmenter(inputs)                          # (B, C, H, W)
        probas = torch.softmax(logits, dim=1)               # (B, C, H, W)
        classes = torch.argmax(probas, dim=1)                # (B, H, W)

    return {
        "classes": classes.cpu().numpy(),
        "probas": probas.cpu().numpy(),
    }


def sauvegarder_segmenter(segmenter, path, n_classes=10, classes=None):
    """Sauvegarde le decodeur de segmentation (pas le backbone).

    Args:
        segmenter: MAESTROSegmenter
        path: Chemin de sortie (.pt)
        n_classes: Nombre de classes
        classes: Liste des noms de classes
    """
    if classes is None:
        classes = CLASSES_NDP0[:n_classes]

    checkpoint = {
        "decoder_state_dict": segmenter.decoder.state_dict(),
        "n_classes": n_classes,
        "classes": classes,
        "embed_dim": segmenter.decoder.embed_dim,
        "target_size": segmenter.decoder.target_size,
        "contrat_entree": _contrat(segmenter.backbone),
    }
    torch.save(checkpoint, path)
    print("  Decodeur sauvegarde: %s" % path)


def charger_segmenter(backbone, decoder_path, device="cpu",
                      freeze_backbone=True):
    """Charge un decodeur de segmentation sauvegarde.

    Args:
        backbone: MAESTROClassifier charge
        decoder_path: Chemin vers le .pt du decodeur
        device: 'cpu' ou 'cuda'
        freeze_backbone: Geler le backbone

    Returns:
        MAESTROSegmenter
    """
    device = torch.device(device)
    checkpoint = torch.load(decoder_path, map_location=device,
                            weights_only=False)

    if checkpoint.get("contrat_entree") != _contrat(backbone):
        raise ValueError(
            "Decodeur entraine avec un autre calcul du backbone (%s, attendu "
            "%s). Le reentrainer avec train_segmentation.py."
            % (checkpoint.get("contrat_entree"), _contrat(backbone)))

    n_classes = checkpoint["n_classes"]
    embed_dim = checkpoint.get("embed_dim", 768)
    target_size = checkpoint.get("target_size", 250)
    classes = checkpoint.get("classes", CLASSES_NDP0[:n_classes])

    print("  Chargement decodeur: %s" % Path(decoder_path).name)
    print("  Classes: %d (%s)" % (n_classes, ", ".join(classes)))

    decoder = SegmentationDecoder(
        embed_dim=embed_dim,
        n_classes=n_classes,
        target_size=target_size,
    )
    decoder.load_state_dict(checkpoint["decoder_state_dict"])

    segmenter = MAESTROSegmenter(backbone, decoder, freeze_backbone)
    segmenter = segmenter.to(device)
    segmenter.eval()

    return segmenter
