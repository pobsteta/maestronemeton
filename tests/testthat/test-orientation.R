# terra::values() est ligne par ligne, array() colonne par colonne : une
# erreur d'ordre transpose silencieusement les patches.

test_that(".valeurs_vers_chw conserve lignes et colonnes", {
  r <- terra::rast(nrows = 4, ncols = 4, nlyrs = 2,
                   xmin = 0, xmax = 4, ymin = 0, ymax = 4)
  terra::values(r) <- cbind(1:16, 101:116)
  arr <- maestronemeton:::.valeurs_vers_chw(terra::values(r), 4L)

  expect_equal(dim(arr), c(2L, 4L, 4L))
  expect_equal(arr[1, , ], terra::as.matrix(r[[1]], wide = TRUE),
               ignore_attr = TRUE)
  expect_equal(arr[2, , ], terra::as.matrix(r[[2]], wide = TRUE),
               ignore_attr = TRUE)
})

test_that("la segmentation MAESTRO n'accepte que DSM + DTM", {
  expect_true(maestronemeton:::.verifier_dem_maestro(c("DSM", "DTM")))
  expect_error(maestronemeton:::.verifier_dem_maestro(c("SLOPE", "TWI")),
               "DSM")
})
