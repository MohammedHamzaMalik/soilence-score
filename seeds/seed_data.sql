-- 8 urban and climate-reference grid cells (>100 km apart; ~9 km ERA5-Land cells mix built surfaces and vegetation)
INSERT INTO sites (code, name, region, location, metadata) VALUES
    ('fi-helsinki',   'Grid cell at Helsinki',   'Uusimaa',            ST_SetSRID(ST_MakePoint(24.94, 60.17), 4326),   '{"climate": "southern_boreal_coastal", "role": "urban_core"}'),
    ('fi-turku',      'Grid cell at Turku',      'Southwest Finland',  ST_SetSRID(ST_MakePoint(22.27, 60.45), 4326),   '{"climate": "southwestern_boreal_maritime", "role": "urban_core"}'),
    ('fi-tampere',    'Grid cell at Tampere',    'Pirkanmaa',          ST_SetSRID(ST_MakePoint(23.76, 61.50), 4326),   '{"climate": "southern_boreal_inland", "role": "urban_core"}'),
    ('fi-jyvaskyla',  'Grid cell at Jyväskylä',  'Central Finland',    ST_SetSRID(ST_MakePoint(25.75, 62.24), 4326),   '{"climate": "central_boreal_lakeland", "role": "urban_core"}'),
    ('fi-joensuu',    'Grid cell at Joensuu',    'North Karelia',      ST_SetSRID(ST_MakePoint(29.76, 62.60), 4326),   '{"climate": "eastern_boreal_continental", "role": "urban_core"}'),
    ('fi-oulu',       'Grid cell at Oulu',       'North Ostrobothnia', ST_SetSRID(ST_MakePoint(25.47, 65.01), 4326),   '{"climate": "northern_boreal_coastal", "role": "urban_core"}'),
    ('fi-sodankyla',  'Grid cell at Sodankylä',  'Lapland',            ST_SetSRID(ST_MakePoint(26.63, 67.37), 4326),   '{"climate": "subarctic_boreal", "role": "cold_reference"}'),
    ('us-sacramento', 'Grid cell at Sacramento', 'California',         ST_SetSRID(ST_MakePoint(-121.49, 38.58), 4326), '{"climate": "hot_summer_mediterranean", "role": "dry_summer_contrast"}')
ON CONFLICT (code) DO UPDATE SET
    name = EXCLUDED.name,
    region = EXCLUDED.region,
    location = EXCLUDED.location,
    metadata = EXCLUDED.metadata;

-- Metric bounds (0.0 is physical volumetric floor, not wilting point; 0.766 is HYPRES organic saturation)
INSERT INTO metrics (code, unit, min_valid, max_valid, description) VALUES
    ('soil_moisture_0_7cm', 'm3/m3',   0.0,   1.0, 'Volumetric liquid soil water content in 0-7 cm layer'),
    ('soil_temp_c',         'C',     -50.0,  60.0, 'Soil temperature in 0-7 cm layer'),
    ('precip_mm',           'mm',      0.0, 500.0, 'Daily total precipitation'),
    ('ndvi',                'ratio',  -1.0,   1.0, 'Normalized Difference Vegetation Index')
ON CONFLICT (code) DO UPDATE SET
    unit = EXCLUDED.unit,
    min_valid = EXCLUDED.min_valid,
    max_valid = EXCLUDED.max_valid,
    description = EXCLUDED.description;