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
    assert mi.MODALITIES["dem"]["patch_size"] == (7, 7)


def test_ancien_checkpoint_inchange():
    x = torch.rand(1, 4, 8, 8) * 255
    out = mi._preparer_inputs({"aerial": x}, torch.device("cpu"))
    torch.testing.assert_close(out["aerial"], x / 255)
