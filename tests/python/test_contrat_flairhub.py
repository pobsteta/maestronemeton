"""Entrainement et inference doivent presenter les memes entrees au modele.

Lancer : python -m pytest tests/python
"""
import json
import sys
from pathlib import Path

import numpy as np
import pytest
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "inst" / "python"))

import maestro_inference as mi
import prepare_pureforest_aerial as prep
from prepare_pureforest_dem import write_dem_geotiff
from pureforest_dataset import PureForestDataset


@pytest.fixture
def patch(tmp_path):
    """Un patch PureForest synthetique, prepare comme en production."""
    rng = np.random.default_rng(0)
    nrgb = rng.integers(0, 256, (256, 256, 4), dtype=np.uint8)
    dtm = 400 + rng.random((256, 256), dtype=np.float32)
    dem = np.stack([dtm + 20, dtm]).astype(np.float32)

    d = tmp_path / "patches" / "p1"
    d.mkdir(parents=True)
    prep.verrouiller_ordre_bandes(tmp_path)
    prep.write_geotiff_4band(d / "aerial.tif", prep.to_chw_nrgb(nrgb, 256))
    write_dem_geotiff(d / "dem.tif", dem, (0., 0., 51.2, 51.2))
    (tmp_path / "labels.csv").write_text("patch_id,label,split\np1,3,train\n")
    return tmp_path, nrgb, dem


def test_entrainement_et_inference_identiques(patch):
    root, nrgb, dem = patch
    train, label = PureForestDataset(root, "train", ["aerial", "dem"])[0]
    assert label == 3

    # Cote R : combine_rvb_irc() fournit R, V, B, PIR en 0-255
    rgbi = np.transpose(nrgb[..., [1, 2, 3, 0]], (2, 0, 1)).astype(np.float32)
    inf = mi._preparer_inputs({"aerial": rgbi[None], "dem": dem[None]},
                              torch.device("cpu"), mi.CONTRAT_FLAIRHUB)
    for m in ("aerial", "dem"):
        torch.testing.assert_close(train[m], inf[m][0])


def test_pir_en_premiere_bande(patch):
    root, nrgb, _ = patch
    x = PureForestDataset(root, "train", ["aerial"])[0][0]["aerial"]
    np.testing.assert_allclose(x[0].numpy(), nrgb[..., 0] / 255, atol=1e-6)


def test_dem_echelle_officielle():
    dem = torch.tensor([420.0, 400.0]).reshape(2, 1, 1)
    out = mi.dem_vers_flairhub(dem).flatten()
    torch.testing.assert_close(out, torch.tensor([0.42, 0.6]))


def test_ancien_ordre_refuse(patch):
    root, _, _ = patch
    p = root / "normalization.json"
    p.write_text(json.dumps({"aerial": {"channel_order": ["R", "G", "B", "NIR"]}}))
    with pytest.raises(RuntimeError, match="Ordre des bandes"):
        PureForestDataset(root, "train", ["aerial"])
    with pytest.raises(SystemExit):
        prep.verrouiller_ordre_bandes(root)


def test_taille_patch_lue_dans_les_poids():
    cle = "model.patch_embed.dem.patchify_bands.0.conv.weight"
    for taille in (7, 32):
        sd = {cle: torch.zeros(768, 2, taille, taille)}
        assert mi.config_modalites(["dem"], sd)["dem"]["patch_size"] == (taille, taille)
    assert mi.MODALITIES["dem"]["patch_size"] == (32, 32)


def test_ancien_checkpoint_inchange():
    x = torch.rand(1, 4, 8, 8) * 255
    out = mi._preparer_inputs({"aerial": x}, torch.device("cpu"))
    torch.testing.assert_close(out["aerial"], x / 255)


# --- Conformite au code IGNF/MAESTRO ---------------------------------------
# Les references ci-dessous sont recalculees naivement d'apres les formules de
# maestro/layers/{embed,utils}.py et maestro/ssl/mim.py.

def _position_naive(cases, grille, dim):
    n = (dim - 8) // 4
    brut = np.zeros((cases, cases, 4 * n))
    for y in range(cases):
        for x in range(cases):
            for k in range(n):
                w = 1 / 10000 ** (k / (n - 1))
                brut[y, x, [k, n + k, 2 * n + k, 3 * n + k]] = (
                    np.sin(x * w), np.cos(x * w), np.sin(y * w), np.cos(y * w))
    c = cases // grille
    return np.stack([brut[i * c:(i + 1) * c, j * c:(j + 1) * c].mean((0, 1))
                     for i in range(grille) for j in range(grille)])


def test_encodage_position_reference():
    out = mi.encodage_position(80, 16, 24).numpy()
    np.testing.assert_allclose(out, _position_naive(80, 16, 24), atol=1e-5)
    # Grille non multiple (S2, 3 tokens) : meme ordre de grandeur de position
    assert mi.encodage_position(80, 3, 24).shape == (9, 16)


def _petit_modele(modalites, officiel):
    torch.manual_seed(0)
    cfg = {m: mi.MODALITIES[m] for m in modalites}
    return mi.MAESTROModel(embed_dim=48, encoder_depth=2, inter_depth=1,
                           num_heads=4, modalities=cfg,
                           officiel=officiel).eval()


def test_groupnorm_reference():
    m = _petit_modele(["aerial"], True)
    pe = m.patch_embed["aerial"]
    x = torch.rand(2, 4, 64, 64)
    brut = pe.patchify_bands[0]["conv"](x)
    norm = torch.nn.GroupNorm(1, 48)
    norm.load_state_dict(pe.patchify_bands[0]["norm"].state_dict())
    torch.testing.assert_close(pe(x), norm(brut).flatten(2).transpose(1, 2))


def test_modele_sensible_a_la_position():
    """Permuter deux patchs change le resultat moyen, sauf ancien calcul."""
    x = torch.rand(1, 4, 64, 64)
    y = x.clone()
    y[..., :16, :16], y[..., 48:, 48:] = x[..., 48:, 48:], x[..., :16, :16]
    for officiel in (True, False):
        m = _petit_modele(["aerial"], officiel)
        with torch.no_grad():
            egal = torch.allclose(m(x).mean(1), m(y).mean(1), atol=1e-5)
        assert egal is not officiel


def test_orbites_s1_encodees_ensemble():
    m = _petit_modele(["s1_asc", "s1_des"], True)
    m.encoder_inter = torch.nn.Identity()
    a, d = torch.rand(1, 2, 6, 6), torch.rand(1, 2, 6, 6)
    with torch.no_grad():
        t1 = m.tokens_par_modalite({"s1_asc": a, "s1_des": d})["s1_asc"]
        t2 = m.tokens_par_modalite({"s1_asc": a, "s1_des": d * 3})["s1_asc"]
    assert not torch.allclose(t1, t2)


def test_sentinel_echelle_officielle():
    t = torch.full((10, 6, 6), 2500.0)
    assert mi.vers_flairhub("s2", t)[0, 0, 0] == pytest.approx(0.5)
    db = torch.full((2, 6, 6), -10.0)   # 0,1 en lineaire
    assert mi.vers_flairhub("s1_asc", db)[0, 0, 0] == pytest.approx(np.log(0.1) / 5)


def test_s2_3d_non_permute():
    x = np.arange(360, dtype=np.float32).reshape(10, 6, 6)
    out = mi._preparer_inputs({"s2": x}, torch.device("cpu"), "flairhub")["s2"]
    np.testing.assert_allclose(out[0].numpy(), x / 5000, rtol=1e-6)


# --- Segmentation ----------------------------------------------------------

@pytest.mark.parametrize("px", [256, 512])
def test_segmentation_garde_la_grille(px):
    import maestro_segmentation as seg

    class Dos(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.model = _petit_modele(["aerial", "dem"], True)
            self.contrat_entree = "flairhub"

    s = seg.creer_segmenter(Dos(), n_classes=3, embed_dim=48, target_size=250)
    s.eval()
    x = {"aerial": torch.rand(1, 4, px, px), "dem": torch.rand(1, 2, px, px)}
    with torch.no_grad():
        assert s(x).shape == (1, 3, 250, 250)
        assert s(x, px).shape == (1, 3, px, px)

    assert s.backbone.model.tokens_par_modalite(x)["aerial"].shape[1] == (px // 16) ** 2


def test_ancien_decodeur_refuse(tmp_path):
    import maestro_segmentation as seg
    dos = torch.nn.Module()
    dos.contrat_entree = "flairhub"
    torch.save({"n_classes": 3}, tmp_path / "d.pt")
    with pytest.raises(ValueError, match="Decodeur entraine"):
        seg.charger_segmenter(dos, tmp_path / "d.pt")
