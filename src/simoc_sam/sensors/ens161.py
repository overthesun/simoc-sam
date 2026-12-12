"""Driver for the ENS161 air quality sensor."""
from . import utils
from .basesensor import AdafruitSensor


class ENS161(AdafruitSensor):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        from adafruit_ens160 import ENS160
        self.sensor = ENS160(self.board.I2C())

    def read_sensor_data(self):
        """Return AQI, TVOC, and eCO2 readings."""
        # Uncomment the following lines to only read new data when available
        # if not self.sensor.new_data_available:
        #    return
        # Accessing this property refreshes the cache, even when it returns False.
        _ = self.sensor.new_data_available
        data = self.sensor.read_all_sensors()
        reading = {
            'aqi': data['AQI'],  # 1-5
            'tvoc': data['TVOC'],  # ppb
            'eco2': data['eCO2'],  # ppm
        }
        if any(value is None for value in reading.values()):
            return
        self.print_reading(reading)
        return reading


if __name__ == '__main__':
    utils.start_sensor(ENS161)
