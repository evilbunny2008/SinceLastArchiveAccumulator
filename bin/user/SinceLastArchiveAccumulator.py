import json
import logging
import math
import os
from collections import deque

import weeutil.weeutil
import weewx
import weewx.engine
import weewx.units
import weewx.xtypes

log = logging.getLogger(__name__)

log.info("SinceLastArchiveAccumulatorService running...")

weewx.units.obs_group_dict["rain_since_last_archive"] = "group_rain"
weewx.units.obs_group_dict["ET_since_last_archive"] = "group_rain"

# Today's highest 10 minute average wind speed, when it happened, and the
# 10 minute vector average wind direction at that moment.
weewx.units.obs_group_dict["day_windSpeed10_max"] = "group_speed"
weewx.units.obs_group_dict["day_windSpeed10_maxtime"] = "group_time"
weewx.units.obs_group_dict["day_windSpeed10_maxdir"] = "group_direction"

# Length in seconds of the rolling window used for the wind direction, matching windSpeed10
WIND_WINDOW = 600

class SinceLastArchiveAccumulatorService(weewx.engine.StdService):

    def __init__(self, engine, config_dict):

        super(SinceLastArchiveAccumulatorService, self).__init__(engine, config_dict)

        self.bind(weewx.NEW_ARCHIVE_RECORD, self.handle_archive_record)
        self.bind(weewx.NEW_LOOP_PACKET, self.new_loop_packet)

        self.rain = 0
        self.ET = 0
        self.values_loop = {}

        # Rolling 10 minute window of wind vectors (dateTime, x, y), plus their running sums
        self.wind_window = deque()
        self.wind_x = 0.0
        # Rolling 10 minute window of wind speeds (dateTime, speed), for drivers that don't supply windSpeed10
        self.speed_window = deque()
        self.speed_sum = 0.0
        self.speed_units = None
        self.wind_y = 0.0

        # Today's sustained wind max, in the unit system given by wind_max_units
        self.wind_day = None
        self.wind_max = None
        self.wind_max_units = None
        self.wind_maxtime = None
        self.wind_maxdir = None
        self.wind_column_warned = False

        # Kept beside weewx.conf, eg /etc/weewx/SinceLastArchiveAccumulator.json
        config_dir = os.path.dirname(config_dict.get("config_path", "/etc/weewx/weewx.conf"))
        self.state_file = os.path.join(config_dir, "SinceLastArchiveAccumulator.json")
        self.binding = config_dict.get("StdArchive", {}).get("data_binding", "wx_binding")

    def handle_archive_record(self, event):
      """ Handle archive records """

      self.ET = 0
      self.rain = 0

      self.add_wind_max(event.record)

      # Archive records aren't merged with earlier ones, unlike loop packets. A merged record
      # still holds the last record's values, eg windSpeed10, so StdArchive's record augmentation,
      # which only adds fields a hardware record is missing, would never update them.

      #log.info(f"New archive record! {event.record}")

    def new_loop_packet(self, event):
      """ Handle loop packets """

      final_record = event.packet

      ET = final_record.get("ET")
      if ET is None:
          ET = 0

      rain = final_record.get("rain")
      if rain is None:
          rain = 0

      self.ET += ET
      self.rain += rain
      final_record["ET_since_last_archive"] = self.ET
      final_record["rain_since_last_archive"] = self.rain

      try:
          self.track_wind(final_record)
      except Exception as exception:
          log.error(f"Unable to track the sustained wind max: {exception}")

      self.values_loop.update(final_record)
      event.packet = self.values_loop

    def track_wind(self, packet):
        """ Update the rolling wind direction and today's sustained wind max """

        ts = packet.get("dateTime")
        units = packet.get("usUnits")
        if ts is None or units is None:
            return

        # Rolling vector average of the wind direction, weighted by speed like WeeWX's vecdir
        speed = packet.get("windSpeed")
        direction = packet.get("windDir")
        if speed is not None and direction is not None and speed > 0:
            x = speed * math.sin(math.radians(direction))
            y = speed * math.cos(math.radians(direction))
            self.wind_window.append((ts, x, y))
            self.wind_x += x
            self.wind_y += y

        while self.wind_window and self.wind_window[0][0] <= ts - WIND_WINDOW:
            (_, x, y) = self.wind_window.popleft()
            self.wind_x -= x
            self.wind_y -= y

        if not self.wind_window:
            self.wind_x = self.wind_y = 0.0

        # Days run midnight to midnight, the same as the daily summaries
        day = weeutil.weeutil.archiveDaySpan(ts)
        if self.wind_day != day:
            self.load_wind_max(day, units)

        # Some drivers, eg SDR, don't supply windSpeed10, so work it out like a Vantage does,
        # as the average wind speed over the last 10 minutes
        if "windSpeed10" not in packet:
            self.average_speed(packet, ts, units)

        speed10 = packet.get("windSpeed10")
        if speed10 is None:
            return

        current = self.wind_max
        if current is not None and self.wind_max_units != units:
            current = self.convert_speed(current, self.wind_max_units, units)

        if current is None or speed10 > current:
            self.wind_max = speed10
            self.wind_max_units = units
            self.wind_maxtime = ts
            self.wind_maxdir = self.wind_direction()
            self.save_wind_max()

    def average_speed(self, packet, ts, units):
        """ Add windSpeed10, the average windSpeed over the last 10 minutes, to the packet """

        if self.speed_units != units:
            self.speed_window.clear()
            self.speed_sum = 0.0
            self.speed_units = units

        speed = packet.get("windSpeed")
        if speed is not None:
            self.speed_window.append((ts, speed))
            self.speed_sum += speed

        while self.speed_window and self.speed_window[0][0] <= ts - WIND_WINDOW:
            self.speed_sum -= self.speed_window.popleft()[1]

        if not self.speed_window:
            self.speed_sum = 0.0
            return

        packet["windSpeed10"] = max(0.0, self.speed_sum / len(self.speed_window))

    def wind_direction(self):
        """ The vector average direction over the rolling window, or None when calm """

        if not self.wind_window or math.hypot(self.wind_x, self.wind_y) < 1e-6:
            return None

        return round(math.degrees(math.atan2(self.wind_x, self.wind_y)) % 360)

    def add_wind_max(self, record):
        """ Add today's sustained wind max to the archive record """

        if self.wind_max is None:
            return

        speed = self.wind_max
        if self.wind_max_units != record["usUnits"]:
            speed = self.convert_speed(speed, self.wind_max_units, record["usUnits"])

        record["day_windSpeed10_max"] = speed
        record["day_windSpeed10_maxtime"] = self.wind_maxtime
        record["day_windSpeed10_maxdir"] = self.wind_maxdir
        if self.wind_maxdir is None:
            record["day_windSpeed10_maxdir_str"] = "N/A"
        else:
            record["day_windSpeed10_maxdir_str"] = weewx.units.Formatter().to_ordinal_compass(
                weewx.units.ValueTuple(self.wind_maxdir, "degree_compass", "group_direction"))

    def load_wind_max(self, day, units):
        """ Start a new day, picking up anything already recorded for it """

        self.wind_day = day
        self.wind_max = None
        self.wind_max_units = None
        self.wind_maxtime = None
        self.wind_maxdir = None

        # The daily summary holds today's max if WeeWX restarted during the day
        try:
            manager = self.engine.db_binder.get_manager(self.binding)
            vt = weewx.xtypes.get_aggregate("windSpeed10", day, "max", manager)
            when = weewx.xtypes.get_aggregate("windSpeed10", day, "maxtime", manager)
            if vt.value is not None:
                self.wind_max = weewx.units.convertStd(vt, units).value
                self.wind_max_units = units
                self.wind_maxtime = when.value
        except (weewx.UnknownAggregation, weewx.UnknownType):
            # windSpeed10 isn't a column in the database, eg it's not in the wview_extended schema.
            # Say so once, not every day: after a restart today's max only counts from then on.
            if not self.wind_column_warned:
                self.wind_column_warned = True
                log.info("windSpeed10 isn't in the database, so after a restart today's sustained wind max only "
                         "counts from then on. To keep it across restarts add the column with: "
                         "weectl database add-column windSpeed10")
        except Exception as exception:
            log.error(f"Unable to read today's sustained wind max from the database: {exception}")

        # Its direction was saved when it happened
        try:
            with open(self.state_file) as f:
                state = json.load(f)
            if self.wind_maxtime is not None and state.get("maxtime") == self.wind_maxtime:
                self.wind_maxdir = state.get("maxdir")
        except FileNotFoundError:
            pass
        except Exception as exception:
            log.error(f"Unable to read {self.state_file}: {exception}")

    def save_wind_max(self):
        """ Save the time and direction of today's max so the direction survives a restart """

        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"maxtime": self.wind_maxtime, "maxdir": self.wind_maxdir}, f)
            os.replace(tmp, self.state_file)
        except Exception as exception:
            log.error(f"Unable to save {self.state_file}: {exception}")

    @staticmethod
    def convert_speed(value, from_units, to_units):
        """ Convert a wind speed between unit systems """

        (unit, group) = weewx.units.getStandardUnitType(from_units, "windSpeed10")
        return weewx.units.convertStd(weewx.units.ValueTuple(value, unit, group), to_units).value
