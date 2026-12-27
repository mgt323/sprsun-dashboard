CREATE TABLE IF NOT EXISTS weather_hourly (
    ts TIMESTAMPTZ PRIMARY KEY,
    temperature_2m DOUBLE PRECISION,
    relative_humidity_2m DOUBLE PRECISION,
    dew_point_2m DOUBLE PRECISION,
    cloud_cover DOUBLE PRECISION,
    wind_speed_10m DOUBLE PRECISION,
    precipitation DOUBLE PRECISION,
    weather_code SMALLINT,
    shortwave_radiation DOUBLE PRECISION,
    direct_radiation DOUBLE PRECISION,
    diffuse_radiation DOUBLE PRECISION,
    surface_pressure DOUBLE PRECISION,
    model TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
