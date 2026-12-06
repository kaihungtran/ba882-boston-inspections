-- int_inspection_area_signals: one row per inspection, with signals from the area around the establishment.
-- Proposed dbt model (ML). Move to dbt/models/intermediate/ once dbt/12-intermediate-models is merged:
-- it refs int_inspections, int_establishment_geo and int_311_geo from that branch.
--
-- Idea: problems near a restaurant (rodent complaints, pest findings at neighbouring restaurants) may signal
-- risk before the restaurant's own record shows it. Each signal is a spatial join on the establishment's
-- point, counted over a window that ends the day BEFORE the inspection (no leakage).
--
--   pest_311_*            311 rodent / pest cases (theme 'pests': Rodent Activity, Pest Infestation, Rat Bite)
--   food_safety_311_90d   other direct food-safety 311 cases (sanitation, food alert, hygiene, facilities; no trash)
--   nearby_*              inspections at OTHER establishments within the radius in the prior 365 days:
--                         how many routine visits (density), the share with a critical, and how many found pests
--
-- NULL means "unknown", not zero: no coordinates for the establishment, or the window starts before the
-- first 311 case on file (the 311 backfill starts 2019-01-01, so 365-day counts exist from 2020-01-01).

{{ config(materialized='table', schema='intermediate') }}

with inspections as (
    select inspection_id, license_number, inspection_date, is_routine, target
    from {{ ref('int_inspections') }}
),

establishments as (
    select license_number, st_geogpoint(longitude, latitude) as point
    from {{ ref('int_establishment_geo') }}
    where latitude is not null and longitude is not null
),

cases as (
    select
        case_id,
        opened_date,
        point,
        food_safety_theme = 'pests'                                     as is_pest,
        food_safety_theme not in ('pests', 'trash')                     as is_other_food_safety
    from {{ ref('int_311_geo') }}
    where is_food_safety
),

coverage as (
    select min(opened_date) as first_311_date from cases
),

-- Pest findings at an inspection, any severity (pest items are almost never rated ***)
pest_inspections as (
    select license_number, inspection_date
    from {{ ref('stg_food_inspections') }}
    where regexp_contains(
        lower(violation_description),
        r'insects rodents animals|controlling pests|dead or trapped|rodent bait|insect control|tracking powders|pesticide'
    )
    group by 1, 2
),

-- 1. 311 cases near each establishment: spatial join once per establishment, then window per inspection
establishment_cases as (
    select e.license_number, c.opened_date, c.is_pest, c.is_other_food_safety
    from establishments as e
    join cases as c
      on st_dwithin(e.point, c.point, {{ var('area_radius_m', 250) }})
),

case_counts as (
    select
        i.inspection_id,
        countif(ec.is_pest and ec.opened_date >= date_sub(i.inspection_date, interval 90 day))   as pest_311_90d,
        countif(ec.is_pest)                                                                      as pest_311_365d,
        countif(ec.is_other_food_safety
                and ec.opened_date >= date_sub(i.inspection_date, interval 90 day))              as food_safety_311_90d
    from inspections as i
    join establishment_cases as ec
      on ec.license_number = i.license_number
     and ec.opened_date < i.inspection_date
     and ec.opened_date >= date_sub(i.inspection_date, interval 365 day)
    group by i.inspection_id
),

-- 2. Inspections at OTHER establishments nearby
neighbor_pairs as (
    select a.license_number, b.license_number as neighbor_license
    from establishments as a
    join establishments as b
      on st_dwithin(a.point, b.point, {{ var('area_radius_m', 250) }})
     and a.license_number != b.license_number
),

neighbor_inspections as (
    select
        np.license_number,
        ni.inspection_date,
        ni.is_routine,
        ni.target,
        pi.license_number is not null                                   as found_pests
    from neighbor_pairs as np
    join inspections as ni
      on ni.license_number = np.neighbor_license
    left join pest_inspections as pi
      on pi.license_number = ni.license_number
     and pi.inspection_date = ni.inspection_date
),

neighbor_counts as (
    select
        i.inspection_id,
        countif(nb.is_routine)                                          as nearby_routine_inspections,
        countif(nb.is_routine and nb.target = 1)                        as nearby_critical_inspections,
        countif(nb.found_pests)                                         as nearby_pest_inspections
    from inspections as i
    join neighbor_inspections as nb
      on nb.license_number = i.license_number
     and nb.inspection_date < i.inspection_date
     and nb.inspection_date >= date_sub(i.inspection_date, interval 365 day)
    group by i.inspection_id
)

select
    i.inspection_id,
    i.license_number,
    i.inspection_date,
    e.license_number is not null                                        as has_location,

    case when e.license_number is null
           or i.inspection_date < date_add(cv.first_311_date, interval 90 day) then null
         else coalesce(cc.pest_311_90d, 0) end                          as pest_311_250m_90d,
    case when e.license_number is null
           or i.inspection_date < date_add(cv.first_311_date, interval 365 day) then null
         else coalesce(cc.pest_311_365d, 0) end                         as pest_311_250m_365d,
    case when e.license_number is null
           or i.inspection_date < date_add(cv.first_311_date, interval 90 day) then null
         else coalesce(cc.food_safety_311_90d, 0) end                   as food_safety_311_250m_90d,

    case when e.license_number is null then null
         else coalesce(nc.nearby_routine_inspections, 0) end            as nearby_routine_inspections_250m_365d,
    safe_divide(nc.nearby_critical_inspections, nc.nearby_routine_inspections)
                                                                        as nearby_critical_rate_250m_365d,
    case when e.license_number is null then null
         else coalesce(nc.nearby_pest_inspections, 0) end               as nearby_pest_inspections_250m_365d
from inspections as i
left join establishments as e
  on e.license_number = i.license_number
cross join coverage as cv
left join case_counts as cc
  on cc.inspection_id = i.inspection_id
left join neighbor_counts as nc
  on nc.inspection_id = i.inspection_id
