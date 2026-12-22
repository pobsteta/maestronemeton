"""
maestro_inference.py
Module Python d'inference pour le modele MAESTRO de l'IGNF.
Appele depuis R via reticulate.

Le modele MAESTRO est un Masked Autoencoder (MAE) multi-modal pre-entraine
sur des donnees d'observation de la Terre :
  - aerial : RGBI 0.2m (4 bandes, patch 16x16)
  - dem    : DSM + DTM 0.2m (2 bandes, patch 32x32)
  - spot   : RGB 1.6m (3 bandes, patch 16x16)
  - s1_asc : Sentinel-1 ascending (2 bandes VV+VH, patch 2x2)
  - s1_des : Sentinel-1 descending (2 bandes VV+VH, patch 2x2)
  - s2     : Sentinel-2 (10 bandes, patch 2x2)

Chaque modalite a son propre encodeur. Les tokens sont ensuite fusionnes
dans un encodeur cross-modal (encoder_inter).

Les modalites manquantes sont simplement ignorees (pas de masking actif).
"""

import math
import types
import sys
import torch
import torch.nn as nn
import torch.nn.functional as F
import numpy as np
from pathlib import Path
import json


# Classes d'essences forestieres PureForest (13 classes)
# Source : fiche dataset Hugging Face IGNF/PureForest
ESSENCES = [
    "Chene decidu",        # 0 - Quercus robur, Q. petraea, Q. pubescens
    "Chene vert",          # 1 - Quercus ilex
    "Hetre",               # 2 - Fagus sylvatica
    "Chataignier",         # 3 - Castanea sativa
    "Robinier",            # 4 - Robinia pseudoacacia
    "Pin maritime",        # 5 - Pinus pinaster
    "Pin sylvestre",       # 6 - Pinus sylvestris
    "Pin noir",            # 7 - Pinus nigra
    "Pin d'Alep",          # 8 - Pinus halepensis
    "Sapin",               # 9 - Abies alba
    "Epicea",              # 10 - Picea abies
    "Meleze",              # 11 - Larix decidua, L. kaempferi
    "Douglas",             # 12 - Pseudotsuga menziesii
]

# Classes regroupees TreeSatAI (7 classes) - LEGACY
# Conserve uniquement pour les checkpoints fine-tunes pre-PureForest.
# Ne pas utiliser pour de nouveaux entrainements (cf. DEV_PLAN.md).
ESSENCES_TREESATAI = [
    "Chene",              # 0 - Quercus spp.
    "Hetre",              # 1 - Fagus sylvatica
    "Pin",                # 2 - Pinus spp.
    "Epicea",             # 3 - Picea abies
    "Douglas/Sapin",      # 4 - Pseudotsuga + Abies (sempervirents sombres)
    "Meleze",             # 5 - Larix spp. (caduc)
    "Feuillus divers",    # 6 - Betula, Populus, Alnus, Fraxinus, Acer, etc.
]

# Configuration des modalites MAESTRO
MODALITIES = {
    "aerial": {"in_channels": 4, "patch_size": (16, 16)},
    "dem":    {"in_channels": 2, "patch_size": (32, 32)},
    "spot":   {"in_channels": 3, "patch_size": (16, 16)},
    "s1_asc": {"in_channels": 2, "patch_size": (2, 2)},
    "s1_des": {"in_channels": 2, "patch_size": (2, 2)},
    "s2":     {"in_channels": 10, "patch_size": (2, 2)},
}

# Le checkpoint utilise "s1" pour le state_dict de l'encodeur S1
# mais "s1_asc"/"s1_des" pour patch_embed et mask_token
S1_ENCODER_KEY = "s1"


# ---------------------------------------------------------------------------
# Contrat d'entree du pre-entrainement FLAIR-HUB
# ---------------------------------------------------------------------------
# Source : IGNF/MAESTRO, maestro/conf/dataset/flair.py et maestro/ssl/mim.py.
#   aerial : bandes PIR, R, V, B ; valeurs / 255
#   dem    : bandes DSM, DTM ; valeurs / 1000, puis bande 2 = 30 * (DSM - DTM)
#   s2     : reflectances (0-10000) / 5000
#   s1     : ln(retrodiffusion lineaire) / 5, ici calcule depuis des dB
# Le contrat fixe aussi l'architecture (GroupNorm, encodages de position et de
# date, encodeur commun aux deux orbites S1) : voir MAESTROModel.
# Aucune normalisation moyenne / ecart-type. L'entrainement
# (pureforest_dataset.py) et l'inference passent par les memes fonctions.

CONTRAT_FLAIRHUB = "flairhub"
ORDRE_AERIAL_FLAIRHUB = ("NIR", "R", "G", "B")
ORDRE_AERIAL_R = ("R", "G", "B", "NIR")   # sortie de combine_rvb_irc()


def dem_vers_flairhub(dem):
    """(..., 2, H, W) DSM/DTM en metres -> echelle du pre-entrainement."""
    if dem.shape[-3] != 2:
        raise ValueError("DEM attendu a 2 bandes (DSM, DTM), recu %d"
                         % dem.shape[-3])
    dsm = dem[..., 0:1, :, :] / 1000.0
    dtm = dem[..., 1:2, :, :] / 1000.0
    return torch.cat([dsm, 30.0 * (dsm - dtm)], dim=-3)


def aerial_rgbi_vers_flairhub(img):
    """(..., 4, H, W) R, V, B, PIR en 0-255 ou 0-1 -> PIR, R, V, B en 0-1."""
    if img.shape[-3] != 4:
        raise ValueError("Image aerienne attendue a 4 bandes, recu %d"
                         % img.shape[-3])
    img = _normaliser_optique(torch.nan_to_num(img))
    idx = [ORDRE_AERIAL_R.index(b) for b in ORDRE_AERIAL_FLAIRHUB]
    return img[..., idx, :, :]


def config_modalites(modalites, state_dict):
    """Specs des modalites, avec canaux et taille de patch lus dans les poids."""
    config = {}
    for m in modalites:
        if m not in MODALITIES:
            continue
        config[m] = dict(MODALITIES[m])
        poids = state_dict.get(
            "model.patch_embed.%s.patchify_bands.0.conv.weight" % m)
        if poids is not None:
            config[m]["in_channels"] = poids.shape[1]
            config[m]["patch_size"] = tuple(poids.shape[-2:])
    return config


def vers_flairhub(mod_name, t):
    """Met une modalite (..., C, H, W) a l'echelle du pre-entrainement."""
    if mod_name == "aerial":
        return aerial_rgbi_vers_flairhub(t)
    if mod_name == "dem":
        t = dem_vers_flairhub(t)
    elif mod_name == "s2":
        t = t / 5000.0
    elif mod_name.startswith("s1_"):
        t = t * (math.log(10.0) / 10.0) / 5.0
    else:
        raise ValueError("Modalite sans contrat FLAIR-HUB : %s" % mod_name)
    return torch.nan_to_num(t)


# Cote d'un token dans la grille de position officielle (160 cases pour
# 102,4 m, soit 0,64 m par case)
CASES_PAR_TOKEN = {"aerial": 5, "dem": 10, "s2": 32, "s1_asc": 32, "s1_des": 32}

DATE_DIM = 8
# Dates inconnues (ni PureForest ni les mosaiques IGN ne les donnent ici) :
# toutes les modalites recoivent le 1er juillet, sans ecart a la reference.
JOUR_PAR_DEFAUT = 182


def encodage_position(cases, grille, dim):
    """Encodage sinus / cosinus 2D officiel, moyenne sur `grille` x `grille`."""
    n = (dim - DATE_DIM) // 4
    omega = 1.0 / (10000 ** (torch.arange(n) / (n - 1)))
    y, x = torch.meshgrid(torch.arange(cases), torch.arange(cases),
                          indexing="ij")
    x, y = x[..., None] * omega, y[..., None] * omega
    enc = torch.cat([x.sin(), x.cos(), y.sin(), y.cos()], dim=-1)
    enc = enc.permute(2, 0, 1)[None].float()
    if cases % grille:
        taille = grille * max(1, round(cases / grille))
        enc = F.interpolate(enc, (taille, taille), mode="bilinear")
    enc = F.avg_pool2d(enc, enc.shape[-1] // grille)
    return enc[0].flatten(1).T                      # (grille^2, dim - DATE_DIM)


def encodage_date(jour=JOUR_PAR_DEFAUT):
    """Encodage de date officiel, ecart a la reference et heure nuls."""
    a = 2 * math.pi * jour / 365.25
    return torch.tensor([0., 0., 0., 0., math.sin(a), math.cos(a), 0., 1.])


# ---------------------------------------------------------------------------
# Architecture MAESTRO (conforme au checkpoint IGNF)
# ---------------------------------------------------------------------------

class PatchifyBands(nn.Module):
    """Patch embedding par modalite: Conv2d + LayerNorm.

    Cles checkpoint:
      patchify_bands.0.conv.weight  (embed_dim, in_ch, patch_h, patch_w)
      patchify_bands.0.conv.bias    (embed_dim,)
      patchify_bands.0.norm.weight  (embed_dim,)
      patchify_bands.0.norm.bias    (embed_dim,)
    """

    def __init__(self, in_channels, embed_dim, patch_size, officiel=False):
        super().__init__()
        self.officiel = officiel
        if isinstance(patch_size, int):
            patch_size = (patch_size, patch_size)
        self.patchify_bands = nn.ModuleList([
            nn.ModuleDict({
                "conv": nn.Conv2d(in_channels, embed_dim,
                                  kernel_size=patch_size, stride=patch_size),
                "norm": nn.LayerNorm(embed_dim),
            })
        ])

    def forward(self, x):
        # x: (B, C, H, W)
        x = self.patchify_bands[0]["conv"](x)   # (B, D, H', W')
        B, D, H, W = x.shape
        if self.officiel:
            # GroupNorm(1) du code IGNF : memes poids qu'un LayerNorm, mais
            # normalisation sur tout le patch et non token par token
            norm = self.patchify_bands[0]["norm"]
            x = F.group_norm(x, 1, norm.weight, norm.bias, norm.eps)
            return x.flatten(2).transpose(1, 2)  # (B, H'*W', D)
        x = x.permute(0, 2, 3, 1)               # (B, H', W', D)
        x = self.patchify_bands[0]["norm"](x)
        x = x.reshape(B, H * W, D)              # (B, N, D)
        return x


class Attention(nn.Module):
    """Multi-head self-attention avec pre-norm.

    Cles checkpoint:
      norm.weight, norm.bias           (embed_dim,)
      to_qkv.weight                    (3*embed_dim, embed_dim)  -- pas de bias
      to_out.0.weight, to_out.0.bias   (embed_dim, embed_dim)
    """

    def __init__(self, embed_dim, num_heads):
        super().__init__()
        self.num_heads = num_heads
        self.head_dim = embed_dim // num_heads
        self.scale = self.head_dim ** -0.5

        self.norm = nn.LayerNorm(embed_dim)
        self.to_qkv = nn.Linear(embed_dim, 3 * embed_dim, bias=False)
        self.to_out = nn.ModuleList([nn.Linear(embed_dim, embed_dim)])

    def forward(self, x):
        B, N, D = x.shape
        residual = x
        x = self.norm(x)

        qkv = self.to_qkv(x).reshape(B, N, 3, self.num_heads, self.head_dim)
        qkv = qkv.permute(2, 0, 3, 1, 4)  # (3, B, heads, N, head_dim)
        q, k, v = qkv.unbind(0)

        attn = (q @ k.transpose(-2, -1)) * self.scale
        attn = attn.softmax(dim=-1)

        out = (attn @ v).transpose(1, 2).reshape(B, N, D)
        out = self.to_out[0](out)
        return residual + out


class FeedForward(nn.Module):
    """Feed-forward avec pre-norm et GELU.

    Cles checkpoint:
      net.0.weight, net.0.bias   LayerNorm(embed_dim)
      net.1.weight, net.1.bias   Linear(embed_dim -> mlp_dim)
      net.4.weight, net.4.bias   Linear(mlp_dim -> embed_dim)
      (net.2 = GELU, net.3 = Dropout -- pas de parametres)
    """

    def __init__(self, embed_dim, mlp_dim, dropout=0.0):
        super().__init__()
        self.net = nn.Sequential(
            nn.LayerNorm(embed_dim),        # net.0
            nn.Linear(embed_dim, mlp_dim),  # net.1
            nn.GELU(),                      # net.2
            nn.Dropout(dropout),            # net.3
            nn.Linear(mlp_dim, embed_dim),  # net.4
        )

    def forward(self, x):
        return x + self.net(x)


class TransformerEncoder(nn.Module):
    """Encodeur Transformer: N couches [Attention, FeedForward] + norm finale.

    Cles checkpoint:
      layers.N.0 = Attention
      layers.N.1 = FeedForward
      norm.weight, norm.bias = LayerNorm finale
    """

    def __init__(self, embed_dim, depth, num_heads, mlp_ratio=4.0):
        super().__init__()
        mlp_dim = int(embed_dim * mlp_ratio)
        self.layers = nn.ModuleList([
            nn.ModuleList([
                Attention(embed_dim, num_heads),
                FeedForward(embed_dim, mlp_dim),
            ])
            for _ in range(depth)
        ])
        self.norm = nn.LayerNorm(embed_dim)

    def forward(self, x):
        for attn, ff in self.layers:
            x = attn(x)
            x = ff(x)
        x = self.norm(x)
        return x


class MAESTROModel(nn.Module):
    """Modele MAESTRO multi-modal reconstruit pour l'inference.

    Charge tous les encodeurs par modalite depuis le checkpoint:
      - model.patch_embed.<mod>  (Conv2d + LayerNorm)
      - model.encoder.<mod>     (9 couches transformer chacun)
      - model.encoder_inter     (3 couches transformer cross-modal)

    A l'inference, seules les modalites fournies sont utilisees.
    Les tokens de toutes les modalites presentes sont concatenes
    puis passes dans encoder_inter.
    """

    def __init__(self, embed_dim=768, encoder_depth=9, inter_depth=3,
                 num_heads=12, mlp_ratio=4.0, modalities=None, officiel=False):
        """`officiel=True` reproduit le calcul du code IGNF/MAESTRO. False
        conserve l'ancien calcul, pour les checkpoints entraines avec lui."""
        super().__init__()
        self.officiel = officiel

        if modalities is None:
            modalities = MODALITIES

        # Patch embeddings par modalite
        self.patch_embed = nn.ModuleDict()
        for mod_name, cfg in modalities.items():
            self.patch_embed[mod_name] = PatchifyBands(
                cfg["in_channels"], embed_dim, cfg["patch_size"], officiel
            )

        # Encodeurs par modalite
        # Note: s1_asc et s1_des partagent le meme encodeur "s1"
        self.encoder = nn.ModuleDict()
        encoder_names = set()
        for mod_name in modalities:
            enc_name = S1_ENCODER_KEY if mod_name.startswith("s1_") else mod_name
            if enc_name not in encoder_names:
                self.encoder[enc_name] = TransformerEncoder(
                    embed_dim, encoder_depth, num_heads, mlp_ratio
                )
                encoder_names.add(enc_name)

        # Encodeur cross-modal
        self.encoder_inter = TransformerEncoder(
            embed_dim, inter_depth, num_heads, mlp_ratio
        )

        self._modalities = modalities
        self._cache_pos = {}

    def _get_encoder_name(self, mod_name):
        """Retourne le nom de l'encodeur pour une modalite."""
        return S1_ENCODER_KEY if mod_name.startswith("s1_") else mod_name

    def forward(self, inputs):
        """
        Args:
            inputs: dict[str, Tensor] avec les modalites presentes.
                    Ex: {"aerial": (B,4,H,W), "dem": (B,2,H,W)}
                    Ou un seul Tensor (B,C,H,W) pour aerial uniquement.

        Returns:
            Tensor (B, N_total, D) des tokens fusionnes.
        """
        # Support pour un seul tenseur (retrocompatibilite aerial)
        if isinstance(inputs, torch.Tensor):
            inputs = {"aerial": inputs}

        return torch.cat(list(self.tokens_par_modalite(inputs).values()), dim=1)

    def _encodages(self, tokens):
        """Encodages de position et de date, par modalite."""
        inconnues = set(tokens) - set(CASES_PAR_TOKEN)
        if inconnues:
            raise ValueError("Encodage de position non defini : %s"
                             % ", ".join(sorted(inconnues)))
        grilles = {m: cote_grille(t) for m, t in tokens.items()}
        # Toutes les modalites couvrent la meme emprise : la plus fine
        # (aerial en pratique) fixe le nombre de cases
        ref = min(grilles, key=lambda m: CASES_PAR_TOKEN[m])
        cases = grilles[ref] * CASES_PAR_TOKEN[ref]
        for m, t in tokens.items():
            cle = (cases, grilles[m], t.shape[-1])
            if cle not in self._cache_pos:
                pos = encodage_position(*cle)
                date = encodage_date().expand(pos.shape[0], -1)
                self._cache_pos[cle] = torch.cat([pos, date], dim=-1)
            tokens[m] = t + self._cache_pos[cle].to(t)
        return tokens

    def tokens_par_modalite(self, inputs):
        """dict[str, Tensor (B, N, D)] : tokens apres l'encodeur commun."""
        tokens = {m: self.patch_embed[m](x) for m, x in inputs.items()
                  if m in self.patch_embed}
        if not tokens:
            raise ValueError("Aucune modalite valide fournie")

        if self.officiel:
            tokens = self._encodages(tokens)
            # s1_asc et s1_des passent ensemble dans l'encodeur "s1"
            groupes = {}
            for m in tokens:
                groupes.setdefault(self._get_encoder_name(m), []).append(m)
        else:
            groupes = {m: [m] for m in tokens}

        ordre, sorties = [], []
        for mods in groupes.values():
            enc = self.encoder[self._get_encoder_name(mods[0])]
            sorties.append(enc(torch.cat([tokens[m] for m in mods], dim=1)))
            ordre += mods

        x = self.encoder_inter(torch.cat(sorties, dim=1))
        return dict(zip(ordre, x.split([tokens[m].shape[1] for m in ordre],
                                       dim=1)))


def cote_grille(tokens):
    """Cote de la grille carree de tokens (B, N, D)."""
    n = tokens.shape[1]
    cote = math.isqrt(n)
    if cote * cote != n:
        raise ValueError("Grille de tokens non carree : %d" % n)
    return cote


class MAESTROClassifier(nn.Module):
    """Classificateur d'essences forestieres base sur MAESTRO.

    Utilise les encodeurs MAESTRO pre-entraines (multi-modal) avec une tete
    de classification par pooling moyen des tokens.
    """

    def __init__(self, embed_dim=768, encoder_depth=9, inter_depth=3,
                 num_heads=12, n_classes=13, modalities=None, officiel=False):
        super().__init__()

        self.model = MAESTROModel(
            embed_dim=embed_dim,
            encoder_depth=encoder_depth,
            inter_depth=inter_depth,
            num_heads=num_heads,
            modalities=modalities,
            officiel=officiel,
        )
        self.contrat_entree = CONTRAT_FLAIRHUB if officiel else None

        # Tete de classification (mean pooling -> projection)
        self.head = nn.Sequential(
            nn.LayerNorm(embed_dim),
            nn.Linear(embed_dim, 256),
            nn.GELU(),
            nn.Dropout(0.1),
            nn.Linear(256, n_classes),
        )

    def forward(self, inputs):
        """
        Args:
            inputs: dict[str, Tensor] ou Tensor (aerial seul).
        """
        features = self.model(inputs)     # (B, N_total, D)
        pooled = features.mean(dim=1)     # (B, D)
        logits = self.head(pooled)        # (B, n_classes)
        return logits


# ---------------------------------------------------------------------------
# Utilitaire pour resoudre les symlinks casses du cache HuggingFace (Windows)
# ---------------------------------------------------------------------------

def _resoudre_chemin_hf(chemin):
    """Resout le chemin reel d'un fichier du cache HuggingFace.

    Sur Windows sans mode developpeur, hfhub cree des symlinks qui echouent.
    Le fichier dans snapshots/ n'existe pas reellement. Le blob reel est dans
    le dossier blobs/ du meme modele. Cette fonction le retrouve.
    """
    import os
    chemin = Path(chemin)

    # Si le fichier est accessible, pas besoin de resolution
    try:
        with open(str(chemin), "rb") as f:
            f.read(1)
        return chemin
    except (PermissionError, FileNotFoundError, OSError):
        pass

    # Remonter jusqu'au dossier snapshots/
    parts = chemin.parts
    for i, part in enumerate(parts):
        if part == "snapshots":
            model_dir = Path(*parts[:i])
            break
    else:
        raise FileNotFoundError(
            "Impossible de trouver le dossier du modele HF pour: %s" % chemin)

    blobs_dir = model_dir / "blobs"
    if not blobs_dir.exists():
        raise FileNotFoundError("Dossier blobs introuvable: %s" % blobs_dir)

    # Chercher le pointer file qui reference le blob
    # Les fichiers pointer HF contiennent juste le hash sha256
    pointer_path = chemin
    if pointer_path.exists():
        try:
            content = pointer_path.read_text(encoding="utf-8").strip()
            # Si c'est un hash (64 chars hex), le blob est blobs/<hash>
            if len(content) == 64:
                blob_candidate = blobs_dir / content
                if blob_candidate.exists():
                    print("  [Windows] Utilisation du blob via pointer: %s"
                          % blob_candidate)
                    return blob_candidate
        except Exception:
            pass

    # Fallback: prendre le plus gros blob (= le checkpoint)
    blobs = list(blobs_dir.iterdir())
    if not blobs:
        raise FileNotFoundError("Aucun blob dans: %s" % blobs_dir)

    biggest = max(blobs, key=lambda p: p.stat().st_size)
    size_mb = biggest.stat().st_size / 1e6
    print("  [Windows] Symlink casse, utilisation directe du blob (%.0f Mo)"
          % size_mb)
    return biggest


# Module stubs pour charger le checkpoint pickle
# ---------------------------------------------------------------------------

def _install_maestro_stubs():
    """Installe des faux modules 'maestro.*' pour que torch.load unpickle."""
    mod_paths = [
        "maestro", "maestro.conf", "maestro.conf.mask",
        "maestro.conf.model", "maestro.conf.data",
        "maestro.conf.train", "maestro.conf.experiment",
        "maestro.model", "maestro.model.mae",
    ]

    class _Stub:
        def __init__(self, *args, **kwargs):
            self.__dict__.update(kwargs)
        def __setstate__(self, state):
            if isinstance(state, dict):
                self.__dict__.update(state)

    for mod_path in mod_paths:
        if mod_path not in sys.modules:
            m = types.ModuleType(mod_path)
            sys.modules[mod_path] = m
            parts = mod_path.rsplit(".", 1)
            if len(parts) == 2 and parts[0] in sys.modules:
                setattr(sys.modules[parts[0]], parts[1], m)

    stub_names = [
        "MaskConfig", "ModelConfig", "DataConfig", "TrainConfig",
        "ExperimentConfig", "Config", "MAE", "MaskedAutoencoder",
    ]
    for mod_path in mod_paths:
        mod = sys.modules[mod_path]
        for attr in stub_names:
            setattr(mod, attr, _Stub)


# ---------------------------------------------------------------------------
# Chargement du modele
# ---------------------------------------------------------------------------

def _load_checkpoint_file(chemin, device):
    """Charge un fichier checkpoint (.ckpt, .pt, .safetensors) et retourne le dict."""
    if chemin.suffix == ".safetensors":
        try:
            from safetensors.torch import load_file
            return load_file(str(chemin), device=str(device))
        except ImportError:
            raise ImportError(
                "Le package 'safetensors' est requis. "
                "Installez-le avec : pip install safetensors"
            )

    # Installer les stubs pour le unpickle du checkpoint MAESTRO
    _install_maestro_stubs()
    # Charger avec retry (Windows: antivirus/HF cache peuvent verrouiller)
    import io
    import time as _time
    last_err = None
    for _attempt in range(5):
        try:
            with open(str(chemin), "rb") as f:
                buffer = io.BytesIO(f.read())
            checkpoint = torch.load(buffer, map_location=device,
                                    weights_only=False)
            last_err = None
            break
        except PermissionError as e:
            last_err = e
            wait = 2 ** _attempt  # 1, 2, 4, 8, 16 secondes
            print("  [ATTENTION] Fichier verrouille, nouvelle tentative "
                  "dans %ds (%d/5)..." % (wait, _attempt + 1))
            _time.sleep(wait)
    if last_err is not None:
        raise PermissionError(
            "Impossible d'ouvrir le checkpoint apres 5 tentatives: %s\n"
            "Fermez les autres applications utilisant ce fichier "
            "(antivirus, autre session R/Python)." % str(chemin)
        ) from last_err
    return checkpoint


def _extract_state_dict(checkpoint):
    """Extrait le state_dict d'un checkpoint (Lightning, custom, ou brut)."""
    if isinstance(checkpoint, dict):
        if "state_dict" in checkpoint:
            return checkpoint["state_dict"]
        elif "model" in checkpoint:
            return checkpoint["model"]
        elif "model_state_dict" in checkpoint:
            return checkpoint["model_state_dict"]
        else:
            return checkpoint
    return checkpoint


def charger_modele(chemin_poids, n_classes=13, device="cpu", **kwargs):
    """
    Charge le modele MAESTRO avec les poids pre-entraines (backbone).

    Le checkpoint est un .ckpt pre-entraine : seul le backbone est charge,
    la tete de classification reste aleatoire.

    Args:
        chemin_poids: Chemin vers le fichier de poids (.ckpt, .pt, .pth, .safetensors)
        n_classes: Nombre de classes de sortie (13 pour PureForest)
        device: 'cpu' ou 'cuda'
        modalites: Liste des modalites a charger. Par defaut toutes.
                   Ex: ["aerial", "dem"] ou ["aerial", "dem", "s2"]

    Returns:
        Modele PyTorch en mode evaluation
    """
    modalites = kwargs.get("modalites", None)
    chemin = Path(chemin_poids)
    device = torch.device(device)

    # Configuration MAESTRO medium (deduite du checkpoint)
    embed_dim = 768
    encoder_depth = 9
    inter_depth = 3
    num_heads = 12

    # Charger les poids
    checkpoint = _load_checkpoint_file(chemin, device)
    state_dict = _extract_state_dict(checkpoint)

    # Detecter si le checkpoint contient deja la tete de classification
    # (= checkpoint fine-tune complet) ou seulement les encodeurs (= pre-train MAE)
    has_head = any(k.startswith("head.") for k in state_dict)

    # Selectionner les modalites
    if modalites is None:
        modalites = list(MODALITIES)
    mod_config = config_modalites(modalites, state_dict)
    # Un checkpoint fine-tune sans contrat garde l'ancien calcul
    officiel = not has_head or (
        checkpoint.get("contrat_entree") == CONTRAT_FLAIRHUB)
    if not mod_config:
        raise ValueError(
            "Aucune modalite valide. Choix: %s" % list(MODALITIES.keys())
        )

    mod_names = list(mod_config.keys())
    print("  Architecture: MAESTRO medium (embed_dim=%d, encoder=%d layers, "
          "inter=%d layers, heads=%d)" % (
              embed_dim, encoder_depth, inter_depth, num_heads))
    print("  Modalites: %s" % ", ".join(
        "%s (%dch, patch %s)" % (k, v["in_channels"], v["patch_size"])
        for k, v in mod_config.items()
    ))
    print("  Sortie: %d classes d'essences" % n_classes)

    # Creer le modele
    modele = MAESTROClassifier(
        embed_dim=embed_dim,
        encoder_depth=encoder_depth,
        inter_depth=inter_depth,
        num_heads=num_heads,
        n_classes=n_classes,
        modalities=mod_config,
        officiel=officiel,
    )

    if has_head:
        # Checkpoint fine-tune: charger tout (tete incluse)
        print("  [INFO] Checkpoint fine-tune detecte (tete de classification incluse)")
        filtered_sd = {k: v for k, v in state_dict.items()
                       if not k.startswith("_") }
        print("  Checkpoint: %d cles (fine-tune complet)" % len(filtered_sd))
        missing, unexpected = modele.load_state_dict(filtered_sd, strict=False)
        if missing:
            print("  [INFO] Cles manquantes: %d" % len(missing))
        if unexpected:
            print("  [INFO] Cles inattendues (ignorees): %d" % len(unexpected))
    else:
        # Checkpoint MAE pre-train: filtrer par modalite, tete sera aleatoire
        prefixes_gardees = ["model.encoder_inter."]
        for mod_name in mod_names:
            prefixes_gardees.append("model.patch_embed.%s." % mod_name)
            enc_name = S1_ENCODER_KEY if mod_name.startswith("s1_") else mod_name
            prefixes_gardees.append("model.encoder.%s." % enc_name)

        prefixes_tuple = tuple(prefixes_gardees)
        filtered_sd = {k: v for k, v in state_dict.items()
                       if k.startswith(prefixes_tuple)}

        print("  Checkpoint: %d cles totales, %d cles utilisees"
              % (len(state_dict), len(filtered_sd)))

        # Charger les poids (mode non strict pour la tete de classification)
        missing, unexpected = modele.load_state_dict(filtered_sd, strict=False)

        # Analyser les cles manquantes
        missing_head = [k for k in missing if k.startswith("head.")]
        missing_other = [k for k in missing if not k.startswith("head.")]
        if missing_other:
            print("  [ATTENTION] Cles manquantes (non-head): %d" % len(missing_other))
            for k in missing_other[:10]:
                print("    - %s" % k)
        if missing_head:
            print("  [INFO] Tete de classification non pre-entrainee "
                  "(%d cles, attendu)" % len(missing_head))
        if unexpected:
            print("  [INFO] Cles inattendues (ignorees): %d" % len(unexpected))

    modele = modele.to(device)
    modele.eval()
    n_params = sum(p.numel() for p in modele.parameters())
    n_pretrained = sum(p.numel() for k, p in modele.named_parameters()
                       if not k.startswith("head."))
    print("  Modele charge sur %s (%s parametres, %s pre-entraines)" % (
        device, format(n_params, ","), format(n_pretrained, ",")))

    return modele


def charger_modele_finetune(chemin_poids, device="cpu", **kwargs):
    """
    Charge un modele MAESTRO fine-tune (backbone + tete entrainee).

    Le checkpoint .pt contient le model_state_dict complet (backbone + head)
    ainsi que les metadonnees (n_classes, classes, modalites).

    Args:
        chemin_poids: Chemin vers le .pt fine-tune
        device: 'cpu' ou 'cuda'
        modalites: Override des modalites (optionnel, sinon lu du checkpoint)

    Returns:
        dict avec 'modele' (PyTorch), 'n_classes', 'classes', 'modalites'
    """
    modalites = kwargs.get("modalites", None)
    chemin = Path(chemin_poids)
    device = torch.device(device)

    checkpoint = _load_checkpoint_file(chemin, device)

    # Extraire les metadonnees du checkpoint fine-tune
    n_classes = checkpoint.get("n_classes", 8)
    classes = checkpoint.get("classes", [])
    ckpt_modalites = checkpoint.get("modalites", ["aerial"])

    if modalites is None:
        modalites = ckpt_modalites

    state_dict = _extract_state_dict(checkpoint)

    # Configuration MAESTRO medium
    embed_dim = 768
    encoder_depth = 9
    inter_depth = 3
    num_heads = 12

    mod_config = config_modalites(modalites, state_dict)
    if not mod_config:
        raise ValueError(
            "Aucune modalite valide. Choix: %s" % list(MODALITIES.keys())
        )

    print("  Chargement modele fine-tune: %s" % chemin.name)
    print("  Classes: %d (%s)" % (n_classes, ", ".join(classes)))
    print("  Modalites: %s" % ", ".join(mod_config.keys()))

    modele = MAESTROClassifier(
        embed_dim=embed_dim,
        encoder_depth=encoder_depth,
        inter_depth=inter_depth,
        num_heads=num_heads,
        n_classes=n_classes,
        modalities=mod_config,
        # Absent des checkpoints anterieurs : ils gardent l'ancien calcul
        officiel=checkpoint.get("contrat_entree") == CONTRAT_FLAIRHUB,
    )

    # Charger TOUS les poids (backbone + head)
    missing, unexpected = modele.load_state_dict(state_dict, strict=False)
    if missing:
        print("  [ATTENTION] Cles manquantes: %d" % len(missing))
        for k in missing[:10]:
            print("    - %s" % k)
    if unexpected:
        print("  [INFO] Cles inattendues (ignorees): %d" % len(unexpected))

    modele = modele.to(device)
    modele.eval()
    n_params = sum(p.numel() for p in modele.parameters())
    print("  Modele fine-tune charge sur %s (%s parametres)" % (
        device, format(n_params, ",")))

    return {
        "modele": modele,
        "n_classes": n_classes,
        "classes": classes,
        "modalites": list(mod_config.keys()),
    }


# ---------------------------------------------------------------------------
# Fonctions de prediction
# ---------------------------------------------------------------------------

def _normaliser_optique(img, max_val=255.0):
    """Normalise les bandes optiques [0,max_val]->[0,1]."""
    if img.max() > 1.0:
        img = img / max_val
    return img


def _normaliser_mnt(mnt):
    """Normalise le MNT/derives terrain en min-max par batch.

    Fonctionne pour tout type de canal terrain (DTM, DSM, pente, TWI, TPI, aspect).
    """
    mnt_min = mnt.min()
    mnt_max = mnt.max()
    if mnt_max > mnt_min:
        return (mnt - mnt_min) / (mnt_max - mnt_min)
    return torch.zeros_like(mnt)


def _preparer_inputs(donnees, device, contrat=None):
    """
    Prepare les inputs multi-modaux pour le modele.

    Args:
        donnees: dict de numpy arrays ou tenseurs par modalite.
                 Ex: {"aerial": (B,4,H,W), "dem": (B,2,H,W)}
                 Ou un seul array (B,C,H,W) pour aerial seul.
                 `aerial` est toujours fourni en R, V, B, PIR.
        contrat: `modele.contrat_entree`. "flairhub" applique le format du
                 pre-entrainement ; None conserve l'ancien pretraitement.

    Returns:
        dict[str, Tensor] normalise et sur le bon device.
    """
    if isinstance(donnees, (np.ndarray, torch.Tensor)):
        donnees = {"aerial": donnees}

    if contrat not in (None, CONTRAT_FLAIRHUB):
        raise ValueError("Contrat d'entree inconnu : %s" % contrat)

    inputs = {}
    for mod_name, data in donnees.items():
        if isinstance(data, np.ndarray):
            t = torch.from_numpy(data.copy()).float()
        else:
            t = data.float()

        # Si (H, W, C) -> (C, H, W)
        n_can = MODALITIES.get(mod_name, {}).get("in_channels")
        if t.dim() == 3 and t.shape[0] != n_can and t.shape[-1] == n_can:
            t = t.permute(2, 0, 1)
        # Si (C, H, W) -> (1, C, H, W)
        if t.dim() == 3:
            t = t.unsqueeze(0)

        # Normalisation selon la modalite
        if contrat == CONTRAT_FLAIRHUB:
            t = vers_flairhub(mod_name, t)
        elif mod_name in ("aerial", "spot"):
            t = _normaliser_optique(t)
        elif mod_name == "dem":
            t = _normaliser_mnt(t)
        elif mod_name.startswith("s1_"):
            # S1 dB: typiquement [-25, 0] -> normaliser
            t = _normaliser_mnt(t)
        elif mod_name == "s2":
            # S2 reflectance: typiquement [0, 10000] -> [0, 1]
            t = _normaliser_optique(t, max_val=10000.0)

        inputs[mod_name] = t.to(device)

    return inputs


def _contrat(modele):
    return getattr(modele, "contrat_entree", None)


def predire_patch(modele, image_np, device="cpu"):
    """
    Predit l'essence forestiere pour un patch d'image.

    Args:
        modele: Modele MAESTROClassifier
        image_np: Array numpy (H, W, C) ou (C, H, W) ou dict de modalites
        device: 'cpu' ou 'cuda'

    Returns:
        dict avec 'classe' (int), 'essence' (str), 'probabilites' (array)
    """
    device = torch.device(device)
    inputs = _preparer_inputs(image_np, device, _contrat(modele))

    with torch.no_grad():
        logits = modele(inputs)
        probs = torch.softmax(logits, dim=1)
        classe = torch.argmax(probs, dim=1).item()

    # Choisir les noms de classes selon le nombre de sorties du modele
    n_out = probs.shape[1]
    names = ESSENCES_TREESATAI if n_out == len(ESSENCES_TREESATAI) else ESSENCES

    return {
        "classe": classe,
        "essence": names[classe] if classe < len(names) else "Classe_%d" % classe,
        "probabilites": probs.cpu().numpy().flatten().tolist(),
    }


def predire_multimodal(modele, donnees, device="cpu"):
    """
    Predit l'essence forestiere a partir de donnees multi-modales.

    Args:
        modele: Modele MAESTROClassifier
        donnees: dict de numpy arrays par modalite.
                 Ex: {"aerial": (B,4,H,W), "dem": (B,2,H,W)}
        device: 'cpu' ou 'cuda'

    Returns:
        dict avec 'classes' (list), 'essences' (list), 'probabilites' (array)
    """
    device = torch.device(device)
    inputs = _preparer_inputs(donnees, device, _contrat(modele))

    with torch.no_grad():
        logits = modele(inputs)
        probs = torch.softmax(logits, dim=1)
        classes = torch.argmax(probs, dim=1).cpu().numpy().tolist()

    # Choisir les noms de classes selon le nombre de sorties du modele
    n_out = probs.shape[1]
    names = ESSENCES_TREESATAI if n_out == len(ESSENCES_TREESATAI) else ESSENCES

    essences = [
        names[c] if c < len(names) else "Classe_%d" % c
        for c in classes
    ]

    return {
        "classes": classes,
        "essences": essences,
        "probabilites": probs.cpu().numpy().tolist(),
    }


def predire_batch(modele, images_np, device="cpu"):
    """
    Predit les essences forestieres pour un batch de patches.

    Args:
        modele: Modele MAESTROClassifier
        images_np: Array numpy (B, C, H, W), valeurs 0-255
        device: 'cpu' ou 'cuda'

    Returns:
        Liste de predictions (codes de classes)
    """
    device = torch.device(device)
    inputs = _preparer_inputs(images_np, device, _contrat(modele))

    with torch.no_grad():
        logits = modele(inputs)
        preds = torch.argmax(logits, dim=1).cpu().numpy()

    return preds.tolist()


def predire_batch_from_values(modele, values_np, patch_h=256, patch_w=256,
                               device="cpu"):
    """
    Predit les essences depuis des matrices de valeurs terra (H*W, C).

    Cette fonction est appelee depuis R via reticulate. Les donnees arrivent
    sous forme (B, H*W, C) depuis terra::values() et sont reorganisees
    en (B, C, H, W) pour PyTorch.

    Args:
        modele: Modele MAESTROClassifier
        values_np: Array numpy (B, H*W, C) depuis terra::values()
        patch_h: Hauteur du patch en pixels
        patch_w: Largeur du patch en pixels
        device: 'cpu' ou 'cuda'

    Returns:
        Liste de predictions (codes de classes)
    """
    device_t = torch.device(device)

    arr = np.array(values_np, dtype=np.float32)

    # Reshape (B, H*W, C) -> (B, H, W, C) -> (B, C, H, W)
    B = arr.shape[0]
    C = arr.shape[-1]
    arr = arr.reshape(B, patch_h, patch_w, C)
    arr = np.transpose(arr, (0, 3, 1, 2))  # (B, C, H, W)

    # Si 4 bandes -> aerial RGBI
    # Si 5 bandes -> aerial RGBI + DEM (1 bande)
    # Si 6 bandes -> aerial RGBI + DEM (2 bandes DSM+DTM)
    if C <= 4:
        inputs = {"aerial": torch.from_numpy(arr)}
    elif C == 5:
        # 4 RGBI + 1 MNT -> on duplique le MNT pour avoir 2 canaux DEM
        aerial = torch.from_numpy(arr[:, :4])
        dem_1ch = torch.from_numpy(arr[:, 4:5])
        dem = torch.cat([dem_1ch, dem_1ch], dim=1)  # (B, 2, H, W)
        inputs = {"aerial": aerial, "dem": dem}
    elif C >= 6:
        aerial = torch.from_numpy(arr[:, :4])
        dem = torch.from_numpy(arr[:, 4:6])
        inputs = {"aerial": aerial, "dem": dem}

    inputs = _preparer_inputs(inputs, device_t, _contrat(modele))

    with torch.no_grad():
        logits = modele(inputs)
        preds = torch.argmax(logits, dim=1).cpu().numpy()

    return preds.tolist()
