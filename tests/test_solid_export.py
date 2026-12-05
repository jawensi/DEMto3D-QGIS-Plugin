"""Run with the matching QGIS Python: python tests/test_solid_export.py."""

from collections import Counter
import importlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from osgeo import gdal, osr
from qgis.core import QgsApplication, QgsProject, QgsRasterLayer
from qgis.gui import QgsMapCanvas
from qgis.PyQt.QtWidgets import QFileDialog, QMessageBox

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "demto3d_solid_test"
spec = importlib.util.spec_from_file_location(
    PACKAGE, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
)
package = importlib.util.module_from_spec(spec)
sys.modules[PACKAGE] = package
spec.loader.exec_module(package)
Dialog = importlib.import_module(PACKAGE + ".DEMto3D_Dialog.DEMto3D_dialog").DEMto3DDialog
Model = importlib.import_module(PACKAGE + ".model_builder.Model_Builder").Model
STL = importlib.import_module(PACKAGE + ".model_builder.STL_Builder").STL


def read_triangles(path, output_format):
    if output_format == "ascii":
        vertices = [
            [float(value) for value in line.split()[1:]]
            for line in path.read_text(encoding="ascii").splitlines()
            if line.strip().startswith("vertex ")
        ]
    else:
        data = path.read_bytes()
        count = struct.unpack_from("<I", data, 80)[0]
        if len(data) != 84 + 50 * count:
            raise AssertionError("Incomplete binary STL")
        vertices = [
            struct.unpack_from("<12fH", data, 84 + 50 * index)[3:12]
            for index in range(count)
        ]
    return np.array(vertices).reshape((-1, 3, 3))


class SolidExportTests(unittest.TestCase):
    def setUp(self):
        gdal.UseExceptions()
        self.tmp = tempfile.TemporaryDirectory(prefix="demto3d-solid-")
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        raster_path = self.directory / "dem.tif"
        dataset = gdal.GetDriverByName("GTiff").Create(str(raster_path), 4, 4, 1, gdal.GDT_Float32)
        dataset.SetGeoTransform((0, 10, 0, 40, 0, -10))
        crs = osr.SpatialReference()
        crs.ImportFromEPSG(3857)
        dataset.SetProjection(crs.ExportToWkt())
        dataset.GetRasterBand(1).WriteArray(np.arange(16, dtype=np.float32).reshape(4, 4) + 100)
        dataset = None
        self.raster = QgsRasterLayer(str(raster_path), "test terrain")
        self.assertTrue(self.raster.isValid())
        QgsProject.instance().addMapLayer(self.raster)
        self.canvas = QgsMapCanvas()
        self.canvas.setDestinationCrs(self.raster.crs())
        self.canvas.setLayers([self.raster])
        iface = types.SimpleNamespace(
            mapCanvas=lambda: self.canvas, mainWindow=lambda: None, actionPan=lambda: None
        )
        self.dialog = Dialog(iface)
        self.dialog.full_extent()
        self.dialog.ui.SpacingLineEdit.setText("10")
        self.dialog.ui.WidthLineEdit.setText("40")
        self.dialog.upload_size_from_width()
        self.dialog.ui.BaseHeightLineEdit.setText("100")
        self.dialog.show()
        QgsApplication.instance().processEvents()

    def tearDown(self):
        self.dialog.close()
        self.dialog.deleteLater()
        self.canvas.setLayers([])
        QgsProject.instance().removeMapLayer(self.raster.id())
        self.raster = None
        self.canvas.deleteLater()

    def test_solid_option_is_hidden_and_cannot_disable_solids(self):
        self.assertFalse(self.dialog.ui.SidesCheckBox.isVisibleTo(self.dialog))
        self.dialog.ui.SidesCheckBox.setChecked(False)
        self.assertTrue(self.dialog.get_parameters()["has_borders"])

    def save_surface_settings(self):
        settings = self.directory / "settings.json"
        self.dialog.ui.SidesCheckBox.setChecked(False)
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(settings), "")), \
                patch.object(QMessageBox, "information"):
            self.dialog.export_params()
        data = json.loads(settings.read_text())
        self.assertTrue(data["has_borders"])
        # Simulate settings saved by a version which allowed open surfaces.
        data["has_borders"] = False
        settings.write_text(json.dumps(data))
        return settings

    def test_imported_surface_settings_always_produce_solid_parameters(self):
        settings = self.save_surface_settings()
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(settings), "")):
            self.dialog.import_params()
        self.assertTrue(self.dialog.get_parameters()["has_borders"])
        self.assertTrue(self.dialog.ui.SidesCheckBox.isChecked())
        self.assertFalse(self.dialog.ui.SidesCheckBox.isVisibleTo(self.dialog))

    def test_legacy_settings_restore_solid_after_surface_export(self):
        settings = self.save_surface_settings()
        data = json.loads(settings.read_text())
        del data["has_borders"]
        settings.write_text(json.dumps(data))
        self.dialog.ui.SidesCheckBox.setChecked(False)
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(settings), "")):
            self.dialog.import_params()
        self.assertTrue(self.dialog.get_parameters()["has_borders"])
        self.assertTrue(self.dialog.ui.borderModelLineEdit.isEnabled())

    def test_real_dem_always_exports_closed_solids(self):
        parameters = self.dialog.get_parameters()
        model = Model(parameters)
        model.run()
        for sides in (True, False, None):
            self.dialog.ui.SidesCheckBox.setChecked(False)
            for output_format in ("binary", "ascii"):
                for divisions in (1, 3):
                    with self.subTest(sides=sides, output_format=output_format, divisions=divisions):
                        parameters = dict(
                            self.dialog.get_parameters(), stl_format=output_format,
                            divideCols=divisions, divideRow=divisions,
                        )
                        if sides is None:
                            del parameters["has_borders"]
                        else:
                            parameters["has_borders"] = sides
                        builder = STL(parameters, str(self.directory / "terrain.stl"), model.get_model())
                        builder.run()
                        self.assertEqual(len(builder.output_files), divisions ** 2)
                        for output in builder.output_files:
                            faces = read_triangles(Path(output), output_format)
                            z = faces[:, :, 2]
                            edges = Counter(
                                tuple(sorted((tuple(face[a]), tuple(face[b]))))
                                for face in faces for a, b in ((0, 1), (1, 2), (2, 0))
                            )
                            self.assertTrue(np.any(np.all(z == 0, axis=1)), "Missing base")
                            walls = np.any(z == 0, axis=1) & np.any(z > 0, axis=1)
                            self.assertTrue(np.any(walls), "Missing walls")
                            self.assertEqual(set(edges.values()), {2}, "STL is not closed")
                            volume = np.einsum(
                                "ij,ij->i", faces[:, 0], np.cross(faces[:, 1], faces[:, 2])
                            ).sum() / 6
                            self.assertGreater(volume, 0)


if __name__ == "__main__":
    app = QgsApplication([], False)
    app.initQgis()
    unittest.main(verbosity=2)
