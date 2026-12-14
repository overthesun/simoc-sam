from unittest.mock import Mock, patch

from simoc_sam.sensors.sgp41 import SGP41


def test_sgp41_initializes_and_conditions_sensor():
    i2c = Mock()
    sensor_device = Mock()

    def initialize_sensor(sensor, **kwargs):
        sensor.board = Mock()
        sensor.board.I2C.return_value = i2c

    with patch('simoc_sam.sensors.sgp41.AdafruitSensor.__init__',
               autospec=True, side_effect=initialize_sensor), \
         patch('simoc_sam.sensors.sgp41.time.sleep') as sleep, \
         patch('adafruit_sgp41.sgp41.SGP41', return_value=sensor_device) as device:
        sensor = SGP41()

    device.assert_called_once_with(i2c)
    assert sensor_device.conditioning.call_count == 10
    assert sleep.call_args_list == [((1,),)] * 10
    assert sensor.sensor is sensor_device


def test_sgp41_read_sensor_data_returns_raw_values_and_indices():
    sensor = SGP41.__new__(SGP41)
    sensor.sensor = Mock()
    sensor.sensor.measure_raw.return_value = (12345, 6789)
    sensor.voc_algorithm = Mock()
    sensor.voc_algorithm.process.return_value = 120
    sensor.nox_algorithm = Mock()
    sensor.nox_algorithm.process.return_value = 80
    sensor.print_reading = Mock()

    reading = sensor.read_sensor_data()

    assert reading == {
        'raw_voc': 12345,
        'raw_nox': 6789,
        'voc_index': 120,
        'nox_index': 80,
    }
    sensor.sensor.measure_raw.assert_called_once_with()
    sensor.voc_algorithm.process.assert_called_once_with(12345)
    sensor.nox_algorithm.process.assert_called_once_with(6789)
    sensor.print_reading.assert_called_once_with(reading)
