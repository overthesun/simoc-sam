import sys
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

from simoc_sam.sensors import utils
from simoc_sam.sensors.ens161 import ENS161


def test_ens161_reads_new_buffered_values(monkeypatch):
    i2c = object()
    board = SimpleNamespace(I2C=Mock(return_value=i2c))
    driver = Mock()
    driver_class = Mock(return_value=driver)
    monkeypatch.setitem(
        sys.modules, 'adafruit_ens160',
        SimpleNamespace(ENS160=driver_class),
    )

    with patch.object(utils, 'import_board', return_value=board), \
         patch.object(utils, 'import_busio'):
        sensor = ENS161()

    driver_class.assert_called_once_with(i2c)
    with patch.object(type(driver), 'new_data_available',
                      new_callable=PropertyMock, create=True) as new_data_available:
        new_data_available.side_effect = [False, True, False, False]

        driver.read_all_sensors.return_value = {
            'AQI': None,
            'TVOC': None,
            'eCO2': None,
            'Resistances': [None, None, None, None],
        }
        assert sensor.read_sensor_data() is None

        driver.read_all_sensors.return_value = {
            'AQI': 2,
            'TVOC': 125,
            'eCO2': 650,
            'Resistances': [10, 20, 30, 40],
        }
        expected = {'aqi': 2, 'tvoc': 125, 'eco2': 650}
        assert sensor.read_sensor_data() == expected

        new_data_available.side_effect = lambda: False
        assert sensor.read_sensor_data() == expected

        driver.read_all_sensors.return_value['TVOC'] = None
        assert sensor.read_sensor_data() is None
        assert new_data_available.call_count == 4
