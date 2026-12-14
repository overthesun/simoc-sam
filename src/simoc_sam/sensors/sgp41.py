"""Driver for the SGP41 VOC/NOx gas sensor."""
import time

from . import utils
from .basesensor import AdafruitSensor


class SGP41(AdafruitSensor):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        from adafruit_sgp41.sgp41 import SGP41 as SGP41Device
        from adafruit_sgp41.gas_index_algorithm import (
            ALGORITHM_TYPE_NOX,
            ALGORITHM_TYPE_VOC,
            GasIndexAlgorithm,
        )
        self.sensor = SGP41Device(self.board.I2C())
        self.voc_algorithm = GasIndexAlgorithm(ALGORITHM_TYPE_VOC)
        self.nox_algorithm = GasIndexAlgorithm(ALGORITHM_TYPE_NOX)
        for _ in range(10):
            self.sensor.conditioning()
            time.sleep(1)

    def read_sensor_data(self):
        """Return the raw VOC/NOx signals and their gas indices."""
        raw_voc, raw_nox = self.sensor.measure_raw()
        reading = dict(
            raw_voc=raw_voc,
            raw_nox=raw_nox,
            voc_index=self.voc_algorithm.process(raw_voc),
            nox_index=self.nox_algorithm.process(raw_nox),
        )
        self.print_reading(reading)
        return reading


if __name__ == '__main__':
    utils.start_sensor(SGP41)
