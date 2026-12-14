"""Offline contract, quota and failure tests for the fixed-campus feed."""
from datetime import datetime, timedelta
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import campus_weather as cw


class CampusTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = cw.Config(Path(tmp.name))
        self.cfg.weather_options.update(QWEATHER_KEY="dummy", QWEATHER_HOST="test.re.qweatherapi.com")
        self.now = datetime.now(cw.weather.TZ).replace(second=0, microsecond=0)
        self.base = {"source":"Open-Meteo","daily":{"time":[str(self.now.date())]}}
        stamp = self.now.isoformat()
        meta = {"attributions":["credit"]}
        value = {"value":8, "unit":"°C"}
        row = dict(temperature=value, condition={"code":"104"}, precipitation={"probability":.6})
        self.parts = {
            "current":dict(row, validTime=stamp, metadata=meta, feelsLike=value,
                           humidity=.72, wind={"speed":{"value":3,"unit":"m/s"}}),
            "rain":{"code":"200","updateTime":stamp,
                    "minutely":[dict(fxTime=stamp,precip="0.3",type="rain")]},
            "hourly":dict(metadata=meta, hours=[
                dict(row, forecastTime=(self.now+timedelta(hours=i)).isoformat()) for i in range(36)]),
            "daily":dict(metadata=meta,days=[dict(forecastStartTime=stamp, daytime=row,
                          temperatureMax=value,temperatureMin=value,astro={
                              "sunrise":self.now.replace(hour=6).isoformat(),
                              "sunset":self.now.replace(hour=18).isoformat()})]),
            "air":dict(metadata=meta, indexes=[{"code":"us-epa","aqi":93},{"code":"cn-mee","aqi":50}]),
        }

    def test_units(self):
        data = cw.normalize(self.parts, self.now)
        self.assertEqual(data["current"]["wind_speed_10m"],10.8)
        self.assertEqual(data["current"]["relative_humidity_2m"],72)
        self.assertEqual(data["hourly"]["precipitation_probability"][0],60)
        self.assertEqual(data["rain"][0]["mm"],.3)
        self.assertEqual(data["credits"],["credit"])
        self.assertEqual(cw.extras(self.parts,self.now)["air"]["aqi"],50)
        self.parts["rain"]["updateTime"] = (self.now-timedelta(minutes=16)).isoformat()
        self.assertNotIn("rain",cw.normalize(self.parts,self.now))
        self.parts["current"]["temperature"]["value"]=9999
        with self.assertRaises(ValueError):
            cw.normalize(self.parts,self.now)

    def test_prevent_duplicates(self):
        def response(url, **kwargs):
            k = next(k for k,v in cw.PATHS.items() if url.endswith(v))
            return cw.httpx.Response(200,json=self.parts[k],request=cw.httpx.Request("GET",url))
        with patch.object(cw.httpx, "get", side_effect=response) as get:
            cw.collect(self.cfg, self.now)
            cw.collect(self.cfg, self.now)
            for _ in range(100):
                self.assertEqual(cw.snapshot(self.cfg)["source"],"和风天气")
            self.assertEqual(get.call_count,5)
            self.assertEqual(cw.snapshot(self.cfg,True)["used"],5)

    def test_missing_or_untrusted_host(self):
        for host in ["", "test.re.qweatherapi.com.invalid"]:
            self.cfg.weather_options["QWEATHER_HOST"]=host
            with patch.object(cw, "fallback", return_value=self.base), patch.object(cw.httpx,"get") as get:
                cw.collect(self.cfg, self.now)
                get.assert_not_called()
                self.assertFalse(cw.snapshot(self.cfg,True)["configured"])

    def test_limit(self):
        self.cfg.weather_options["QWEATHER_CAP"]="1"
        with patch.object(cw, "fallback", return_value=self.base), patch.object(cw.httpx,"get",side_effect=TimeoutError) as get:
            cw.collect(self.cfg, self.now)
            self.assertEqual(get.call_count,1)
            self.assertEqual(cw.snapshot(self.cfg,True)["used"],1)
            self.assertEqual(cw.snapshot(self.cfg)["source"],"Open-Meteo")

    def test_superseded_alert_removed(self):
        item = dict(id="old",messageType={"code":"alert"},issuedTime=self.now.isoformat(),
                    senderName="test",description="notice")
        self.parts["alerts"] = dict(metadata={"attributions":[]},alerts=[
            item,dict(id="new",messageType={"code":"cancel","supersedes":["old"]})])
        self.assertEqual(cw.extras(self.parts,self.now)["bulletins"]["items"],[])


if __name__ == "__main__":
    unittest.main()
