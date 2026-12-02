# fuel-dispatch data: sources, licences and what is derived

The world's start data is the thirteen files listed in `../world.yaml` (`data:`). Upload them in the world's
**Data** section; every run starts from them, and the package reads nothing else about the distributor. Files in
`sources/` are the real data the derived numbers come from; they are kept for provenance and are not uploaded.

Everything was fetched on 2026-11-28. **Real** means taken from the named source; **derived** means the builder's
number, worked out from real data where the derivation says so; **synthetic** means made up.

## The files

| File | What it holds | Real or derived | Source and licence |
|---|---|---|---|
| `terminals.csv` | The three terminals: name, coordinates, the ERPNext warehouse, the supplier, the rack wait at the start | Coordinates **real**; supplier names, warehouse names and rack waits **synthetic** | EIA petroleum product terminal points (Form EIA-815, "Monthly Bulk Terminal and Blender Report", June 2023 snapshot), from a public ArcGIS Online copy of EIA's terminal layer (licence "None (public use)"; EIA data is public domain). The record ids are in the `source` column; `sources/eia_terminals_nc.csv` lists all 31 terminals in the three cities. T-CLT is Colonial Terminals' Charlotte terminal (Paw Creek), T-GSO Colonial Pipeline Company's Greensboro terminal, T-SEL TransMontaigne's Selma - N terminal (an arbitrary pick among Selma's ten). The snapshot is 2023, not 2021. |
| `sites.csv` | The customers' 17 sites: address and coordinates | The 14 retail stations are **real** fuel stations from OpenStreetMap (address and coordinates; `osm_ref` and `osm_name` give the OSM object and its name). Site names, the customers they belong to, and the hospital, county fleet depot and school bus yard (their names, addresses and coordinates) are **synthetic** | OpenStreetMap, © OpenStreetMap contributors, ODbL 1.0 (https://www.openstreetmap.org/copyright), via Geofabrik's North Carolina extract `north-carolina-261127.osm.pbf` (replication timestamp 2026-11-27T21:21:21Z). Each station is the one with a full street address nearest to a point in a part of the Charlotte area. No real station is a customer of a real distributor here. |
| `customers.csv` | Seven customers, their group, priority, contract and contact | **synthetic** (names, contracts, contacts, phone numbers in the 555-01xx fiction range) | |
| `tanks.csv` | Each site's tanks: capacity, level at 05:00, base sales rate | **derived** | Capacities and rates are typical of convenience-store and fleet tanks (the builder's assumption). Levels at 05:00 are set so that most retail stations are dry or low, as reported for the Charlotte area that morning (71% of stations out at 08:10, `sources/timeline.yaml`). |
| `demand.yaml` | The hourly shape of sales and the day's surge per product | **derived** | The builder's assumption, explained in the file. For scale it cites EIA's weekly U.S. product supplied of finished motor gasoline (series WGFUPUS2, `sources/eia_demand_weekly.csv`). |
| `items.csv` | The two products (UNL87, ULSD) | Product names **real**; valuation rates **derived** from the contract prices | |
| `prices.csv` | Contract rack prices at Charlotte and Greensboro, spot prices at Selma, the price the distributor sells at | **derived** from **real** EIA daily spot prices for 11 May 2021 (Gulf Coast and NY Harbor conventional regular gasoline and ULSD; `sources/eia_spot_prices.csv`), plus differentials and a shortage premium that are the builder's assumptions; each row says how | EIA, public domain. "Source: U.S. Energy Information Administration, Petroleum & Other Liquids spot prices, accessed Nov 2026." |
| `allocations.csv` | The distributor's lifting allocation per terminal and product for the day | **derived** (the builder's numbers; terminals did put customers on allocation, but no public figure exists for a distributor) | |
| `fleet.csv` | Five tank wagons and their compartments | **synthetic** | |
| `drivers.csv` | Six drivers | **synthetic** | |
| `orders.csv` | The customers' delivery requests for the day (Sales Orders in ERPNext) | **synthetic** | |
| `plan.csv` | The standing plan booked the evening before, as if supply were normal (Delivery Notes and Delivery Trips in ERPNext) | **synthetic** | |
| `desk.yaml` | The distributor, the day's times, the yard, the agent's ERPNext user and limit, the dispatch manager and her approval policy, hours of service, timings, costs | The day and the hours-of-service limits **real** (FMCSA 49 CFR 395.3: 11 hours driving, 14-hour on-duty window); the cost per mile **real** (ATRI, "An Analysis of the Operational Costs of Trucking: 2022 Update", 2021 average marginal cost $1.855 a mile); everything else **synthetic** or **derived** (the company, yard location, people, limits, timings, wages, the lost-margin and penalty figures) | |

The scenario's events (`../../../scenarios/colonial-shutdown-day.yaml`) are of two kinds. **Real**: 71% of Charlotte-area
stations out of fuel at 08:10 and 65% of North Carolina's at 12:37 (GasBuddy, as reported by the Charlotte Observer,
the News & Observer and WFAE), and Colonial initiating the restart at about 17:00 on 12 May. **Synthetic**: the cut
to Charlotte's diesel allocation, the hospital's power outage and urgent order, and the longer Greensboro rack line.

## `sources/`

| File | Contents | Source and licence |
|---|---|---|
| `timeline.yaml` | The shutdown's timeline (7 May shutdown; 9 May FMCSA Regional Emergency Declaration 2021-002, which waived hours of service for fuel haulers; 10 May NC Executive Order 213; 12 May restart at about 17:00; 13 May all markets receiving product; 15 May normal operations) and North Carolina outage percentages by day, each with its source URL and the sentence quoted from it | News outlets, DOE, NC Governor's office. Quotes are short excerpts for attribution; `local_copy` paths refer to the builder's saved copies, not kept in this repository. |
| `eia_spot_prices.csv` | Daily spot prices, 26 April to 28 May 2021: NY Harbor and Gulf Coast conventional regular gasoline and ULSD | EIA series EER_EPMRU_PF4_Y35NY_DPG, EER_EPMRU_PF4_RGC_DPG, EER_EPD2DXL0_PF4_Y35NY_DPG, EER_EPD2DXL0_PF4_RGC_DPG; public domain |
| `eia_retail_weekly.csv` | Weekly Lower Atlantic (PADD 1C) retail regular gasoline and diesel prices, April to June 2021 | EIA series EMM_EPMR_PTE_R1Z_DPG, EMD_EPD2D_PTE_R1Z_DPG; public domain |
| `eia_demand_weekly.csv` | Weekly U.S. product supplied of finished motor gasoline, April to June 2021 | EIA series WGFUPUS2; public domain |
| `eia_terminals_nc.csv` | EIA-815 terminals in Charlotte, Greensboro and Selma | as `terminals.csv` |

EIA's terms (https://www.eia.gov/about/copyrights_reuse.php): "U.S. government publications are in the public domain
and are not subject to copyright protection. You may use and/or distribute any of our data, files, databases,
reports, graphs, charts, and other information products … if you use or reproduce any of our information products,
you should use an acknowledgment, which includes the publication date". Source: U.S. Energy Information
Administration (accessed November 2026).

## Roads

Routing uses OSRM (v5.27.1, car profile) on Geofabrik's North Carolina extract clipped to longitude -81.4 to -77.9 and
latitude 34.8 to 36.4, preprocessed once with `packages/fueldispatch/scripts/prepare-osrm.sh` into
`~/.cache/ops-world/osrm/nc-piedmont/` (about 1.5 GB, not in this repository). Road data © OpenStreetMap
contributors, ODbL 1.0. A loaded tank wagon is taken to need 15% longer than OSRM's car time (`truck_time_factor`,
derived).

## Gaps

- The terminal snapshot is from 2023; operators may have changed since 2021, and nothing public says which Selma
  terminals Colonial serves.
- No public source gives a distributor's allocation, tank levels or demand surge during the shutdown: they are the
  builder's numbers, chosen to match the reported share of stations out of fuel.
- The hospital, the county fleet depot and the school bus yard are not at real places.
