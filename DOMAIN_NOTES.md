# Domain Notes: Prefilled-Syringe (PFS) Fill Line

Fictional plant, synthetic data. Notes from discovery interviews with the process engineer.
Each step lists what happens and why. See `PROBLEM_STATEMENT.md` for the problem being solved.

## 1. The line
- 3 lines (A, B, C). Each line has two filter integrity test carts:
  - **Cart 1:** filters the formulation (drug solution) when it is transferred.
  - **Cart 2:** the final sterilizing filter, just before the filler.
- 4 crews per line, day and night shifts, rotating every 2 days.

### Carts per line
| Line | Cart 1 (formulation) | Cart 2 (final fill) |
|---|---|---|
| LINE-A | FITC-A1 | FITC-A2 |
| LINE-B | FITC-B1 | FITC-B2 |
| LINE-C | FITC-C1 | FITC-C2 |

- **Naming:** FITC = filter integrity test cart. The letter is the line, the number is the role
  (`FITC-B1` = line B, cart 1). Lines are letters (A, B, C), never numbers.
- **Same type, different machines:** 6 physical carts of the same kind. A cart never moves to another line.
- **Each cart has its own normal level** (healthy flows differ slightly between carts) and its own
  maintenance history. Compare each cart to its own history, not to an average of all carts.
- **Why two carts per line:** two filters in two positions (formulation transfer, before the filler), each
  tested on its own cart next to it. Both are prepared and tested at the same time, and no cart is moved or
  reconnected between positions.
- **The cart is the test machine, the filter is the thing tested.** The cart is reusable equipment; the
  filter is single-use. A worn seal or drifting sensor in the cart can make a good filter look bad, or a bad
  filter look good.
- **In the data,** each system writes the cart differently (`B1`, `FITC_B1`, `Cart B1`, `FITC-B1`,
  `PLT1-LB-FITC1`). `FITC-B1` is the official ID in `data/reference/equipment_master.csv`; silver maps every
  spelling to it.

## 2. The filter
- **What:** a sterilizing-grade filter capsule: a 0.2 µm PES (polyethersulfone) membrane in a plastic housing.
- **Why:** it removes bacteria from the drug solution. The products cannot be heat-sterilized after filling,
  because heat would damage the drug. So the solution is sterilized by filtration and kept sterile afterwards.
- **Single-use:** a new filter for every batch, discarded after the batch. Never cleaned or reused.
  - So filters do not wear out. Equipment around them does (carts, sensors, autoclave).
- **Assembly:** the capsule plus tubing and connectors. Built by the operator and connected to the test cart.
- **Lots and suppliers:** filters come from two suppliers. Each delivery is a lot.
  QC checks the supplier certificate (CoA) and boxes visually at receipt — it does **not** run its own
  integrity test, so a lot can pass QC and still be defective (the first plant test is Pre-IT on the cart).
- **Bubble point (`coa_bubble_point_bar`):** the supplier's pre-shipment test. The membrane is wetted and
  gas pressure is raised until bubbles push through the largest pores. Bigger pores give way at lower
  pressure, so **higher = tighter filter**. Limit: **≥ 3.2 bar** (`filter_bubble_point_min_bar`).

## 3. The integrity test (diffusion method)
- **Why:** a damaged membrane looks the same as a good one. The test is the only proof the filter is intact.
- **How:**
  1. The membrane is wetted, so water fills the pores.
  2. The cart applies gas pressure (2500 mbar) on the inlet side, then closes off the gas supply.
  3. Intact membrane: only a small amount of gas dissolves in the water and passes through slowly. Low flow.
  4. Damaged membrane: gas passes through the open path. High flow.
  5. The cart measures how fast the **inlet pressure drops** (pressure decay) and calculates the diffusion
     flow in mL/min from it, then compares it to the limit.
- **Why measure on the inlet side:** nothing has to touch the filter outlet, which must stay sterile.
- **Consequence:** any gas lost on the inlet side counts as flow through the filter. Temperature changes
  during the test also shift the result.
- **Simplification in our data:** the historian reports the calculated flow and the pressure signal; the
  pressure falls faster when there is a leak.
- **High flow does not always mean a bad filter.** It can also come from:
  - a leak in the cart (for example a worn seal: gas escapes from the cart's own connections and is counted
    as filter flow),
  - a bad connection,
  - a membrane that was not fully wetted,
  - a sensor reading wrong (a sensor drifting low can also hide a real failure).
  - This is why investigations are hard.

### Test pressure and test steps
- **Test pressure is 2500 mbar for every test** (Pre-IT, PUPSIT, post-use). Same recipe for all three.
  Source: `data/reference/spec_limits.yaml` (`test_pressure_mbar`, fictional).
- The cart records a **step** signal (StepIndex) showing which phase of the test it is in. Pressure seen in
  the data at the start of each step:

  | Step | What happens | Pressure |
  |---|---|---|
  | 0 | idle | ~0 mbar |
  | 100-200 | init, start pressurizing | ~0 |
  | 300-400 | pressurizing | ~625, then ~2125 |
  | 500 | stabilize | ~2500 |
  | 600 | checks | ~2500 |
  | 1200 | measure | ~2500 |
  | **1300** | **test complete: flow at this moment is the result** | ~2500 |
  | 1400 | release pressure | ~2500, then falling |
  | 1500 | cleanup | ~0 |
  | 9999 | aborted (no result) | ~1025 (stopped while pressurizing) |

- **Reaching 2500 mbar does not mean the test is complete.** It means the test conditions are reached; only
  then can the cart measure.
- **Step 1300 marks completion.** The flow at 1300 is the test result.
- **Pressure is the test condition, not the result.** It should be stable at ~2500 mbar (2490-2510) during
  measuring (1200-1300). Too low or falling → the flow result is not valid; a leak in the cart shows as
  pressure dropping faster than normal.
- Every completed test reaches step 1300 exactly once, so counting 1300s counts completed tests. Aborted
  tests jump to 9999 and never reach 1300.

## 4. One batch, step by step

### Filter preparation (about 5 to 6.5 hours)
| Step | What | Why |
|---|---|---|
| 1. Build | Operator builds two assemblies, one per cart. | A new sterile path for every batch. |
| 2. Wet | Wet the membrane with water for injection, at least 60 s. | The diffusion test only works on a fully wet membrane. Short wetting gives falsely high flow. |
| 3. Pre-IT | Integrity test before sterilization. Limit ≤ 1.6 mL/min. | Catches a filter damaged in manufacturing or transport, or a wrong build, before spending 3 to 4 hours on sterilization. A failure here is cheap. |
| 4. Autoclave | Steam-sterilize both assemblies together. 121 to 124 °C, at least 30 min hold. | The filter sterilizes the solution, but everything after the filter (housing outlet, tubing, connectors) must also be sterile. |
| 5. Re-wet | Wet the membrane again. | Sterilization dries the membrane. |
| 6. PUPSIT | Integrity test after sterilization, before use. Limit ≤ 4.2 mL/min. | Steam (heat, pressure changes, drying) or handling can damage the membrane. Regulators expect this test (EU GMP Annex 1). Flows are naturally higher after sterilization, so the limit is higher. |

### Filling (about 18 to 28 hours)
| Step | What | Why it is monitored |
|---|---|---|
| 7. Tubs | Sterile syringes arrive in tubs: 160 per tub (10 × 16 nest), sealed with a Tyvek lid. | |
| 8. Tyvek removal robot | Removes the lid and liner inside the isolator. | Alarms (lid not removed, liner tear, low cup vacuum) cause stops and downtime. |
| 9. Rotary filler | 10 needles fill the syringes. Fill weight checked per needle every 30 min. Target 1.0 mL or 0.5 mL depending on product. | Underfill or overfill is a quality defect. A worn dosing pump affects one needle. |
| 10. Vacuum stoppering | Two stations pull a vacuum and push the plunger stopper in. Vacuum and plunger depth checked every 30 min. | Weak vacuum gives wrong plunger depth. |

### After filling
| Step | What | Why |
|---|---|---|
| 11. Post-use test | Integrity test after filtration. Limit ≤ 4.5 mL/min. | Proves the filter stayed intact during the whole filtration. If it fails on a `COMPLETED` batch, product was already filled through that filter (highest GMP risk). |

- Only `COMPLETED` batches have post-use tests (`CANCELLED` batches were never used for filling).
- The test ends **5–30 min before** MES `batch_end`.

### Timing
Typical times per batch on one line. They vary from batch to batch.

**Filter preparation**
| Step | Typical time | Note |
|---|---|---|
| Build both assemblies | 30 to 55 min | The second cart starts 0 to 20 min after the first. |
| Wetting | 80 to 110 s | Minimum 60 s. Short wetting (25 to 55 s) gives falsely high results. |
| Pre-IT (one attempt) | about 3 min | 170 to 200 s. |
| Retest after a failed attempt | +4 to 9 min | Short wetting: re-wet (85 to 115 s) plus 2 min, then retest. |
| Wait for autoclave | 15 to 35 min | Starts after both Pre-ITs are done. |
| **Autoclave cycle** | **about 3.5 to 4 h** | Heat-up and air removal (~45 min), hold (30 to 33 min), cool-down and drying (2.5 to 3 h). |
| Wait after autoclave | 10 to 45 min | |
| Re-wetting | 80 to 110 s, plus 1 min | |
| PUPSIT (one attempt) | about 3 min | |
| **Total preparation** | **about 5 to 6.5 h** | Mostly the autoclave. |

**Filling and after**
| Step | Typical time |
|---|---|
| Wait before filling | 15 to 40 min |
| **Filling** | **18 to 28 h** |
| Wait after filling | 10 to 45 min |
| Post-use test | about 3 min per attempt |

**Complete batch**
- First assembly build to end of post-use test: **about 24 to 36 h**.
- Changeover before the next batch (cleaning, line clearance, staging): **5 to 10 h**.
- One line starts a new batch about every **1.5 days**.

**Batch size (one tub is not one batch)**
- One tub = 160 syringes. The line fills about **95 to 115 tubs per hour** (one tub every ~35 s),
  about **16,000 syringes per hour**.
- One batch (18 to 28 h of filling) = about **1,700 to 3,200 tubs** = about **280,000 to 510,000 syringes**.
- **Why it matters:** if a post-use test fails, a few hundred thousand syringes are at risk. One filter
  failure is expensive.

**When something fails**
- Retests add minutes.
- A replacement assembly adds **about 5 to 6 h** (its own build, Pre-IT and a separate autoclave cycle).
- A cancelled batch has no filling; it ends after the replacement fails.

## 5. When a test fails
1. Operator checks connections and wetting, re-wets if wetting was short, then retests. Maximum 3 attempts.
2. All 3 fail: the assembly is rejected, a deviation is opened in QMS, and a replacement assembly is built and tested.
3. The replacement also fails: the batch is cancelled.
- **Why up to 3 attempts:** many first failures come from setup (connection, wetting), not from the filter.

## 6. What the test pattern suggests
| Pattern | Points towards |
|---|---|
| Pre-IT normal, PUPSIT high | Autoclave, or something between the two tests. |
| Pre-IT and PUPSIT both high | Filter lot, cart leak, or wetting. |
| First attempt high, retest passes after re-wetting | Incomplete wetting (procedure). |
| High on every cart that used one lot | Filter lot (supplier). |
| High on one cart only, rising over many batches | Cart (for example seal wear). |
| Flows slowly falling on one cart | Sensor drift. Real failures may be hidden. |

These are starting points, not conclusions. Several causes can overlap in time, so each must be checked
and ruled in or out with evidence.

## 7. QMS (Quality Management System)
- **What:** software where the quality team records quality events. The main record here is a **deviation**:
  something that did not follow the procedure or the spec.
- **Why it matters:** a filter integrity test that fails all 3 attempts must be recorded as a deviation.
- **Two stages:**
  - **Open:** what happened, line, batch, equipment, and an initial assessment (first guess, can be wrong).
  - **Closed:** confirmed root cause and corrective action. Takes 2 to 6 weeks.
- QMS also holds CAPAs (corrective and preventive actions) and change controls.
- QA owns QMS. A deviation cannot be closed without QA approval.
- Closed deviations are a record of past cases. The same failure can recur on another cart.

## 8. ERP (material movements and genealogy)
ERP records **which materials, and which lot of each, were used for each batch**.

### The materials in a PFS batch (in our data)

| Material | What it is | Quantity per batch | Example |
|---|---|---|---|
| Syringe 1 mL, nested 160/tub | The empty glass syringes, 160 per tub | number of **tubs** | 2,168 tubs |
| Plunger stopper | The rubber stopper pushed in after filling | number of **stoppers** = tubs × 160 | 2,168 × 160 = 346,880 |
| Filter capsule 0.2 µm | The sterilising filter on the FIT cart | **1 per cart = 2 per batch** (cart 1 and cart 2) | 2 rows |

*(The drug product itself isn't in this ERP data. Only the components are.)*

### What ERP is
- The plant's **inventory and orders system**. It knows what's in the warehouse.
- When material leaves the warehouse for a batch, ERP records an **issue** (`261`). Stock goes down, and the batch is recorded as having used that lot.
- `process_order` is ERP's own number for the batch. `batch_id` links it to MES.

### Why the plant records this (genealogy)
- GMP requires **traceability**: for every batch, you must be able to say which lot of every component went into it.
- Example: if the supplier warns that filter lot `VL1-1025` is defective, the plant uses ERP to find **every batch** that used it, and can recall them.

### Why it matters for our agent
- An investigation asks "do failures cluster on one **filter lot**?" (a bad lot) or on one **cart** (a worn seal).
- Only ERP can answer which lot was in which batch. So a blank or wrong lot in ERP directly damages the investigation.

## 9. Autoclave (steam sterilisation)
An autoclave is a large **steel chamber that sterilises things with hot, pressurised steam**. Hospitals use the same kind of machine to sterilise surgical instruments.

### How it works
1. The filter assemblies are put inside, and the door is locked.
2. The air is removed, and **steam** is pumped in under pressure.
3. It's held at **121–124 °C for at least 30 minutes**. That kills all bacteria and spores.
4. The steam is removed, and the load is cooled and dried.
5. The whole cycle takes about 4 hours.

### Why steam under pressure
- At normal pressure, water boils at 100 °C, which isn't hot enough to kill spores.
- Under pressure, steam gets to 121 °C and above.

### In your plant
- **AC-01:** sterilises filters for Line A.
- **AC-02:** sterilises filters for Lines B and C.
- It records each cycle: start, end, highest temperature and hold time (`autoclave/cycles.csv`).

## 10. Cart alarms (FIT cart control system)
A **cart alarm** is a warning message that the **FIT cart's own control system** raises when something isn't normal while running an integrity test (one row = time, cart, code, text).

To test the filter at **2,500 mbar**, the cart depends on a steady **air supply** from the plant and **tight connections** (seals, tubing) between the cart and the filter.

### The 4 alarms in our data

| Code | Text | Meaning in plain words | What it usually points to |
|---|---|---|---|
| A-101 | Low supply air pressure (transient) | The plant's air supply dipped briefly. The test usually carries on | The plant air system, not the cart |
| A-990 | Test aborted – supply pressure unstable | Pressure wasn't steady enough, so the cart **stopped the test** (repeat needed, attempts + 1) | Air supply; causes aborted tests |
| A-210 | Pressure decay high during stabilization | Pressure **dropped too fast** while holding steady before measuring | **A leak**: worn cart seal, loose connection, or incomplete wetting |
| A-205 | Pressure stability warning | Pressure moved more than normal | Mild early sign of the same problems |

### Why it matters for investigations
- **Many A-210 alarms on one cart** → points to **that cart** (e.g., worn seal), not the filter lot.
- **A-101 / A-990 on several carts at the same time** → points to the **plant air supply**, a shared cause.
- Alarms just before a failed test are citable evidence for the agent (e.g., *"cart B1 raised 3 A-210 alarms in the week before the PUPSIT failure"*).

### Rule to remember
- **Supply alarms (`A-101`, `A-990`):** the plant's air supply (dipped or unstable enough to abort). Often hits **several carts at the same time**.
- **Decay and stability alarms (`A-210`, `A-205`):** during stabilization the supply is **closed off**, so pressure dropping too fast means **gas is escaping** (worn seal, loose connection, or incomplete wetting) — **not** a supply problem. Usually **one cart, repeating**.
- There is no "pressure rising too high" alarm in our data.

## 11. Source systems
See `DATA_OVERVIEW.md` (9 source systems, delivery and recording frequency).

## 12. References
- Video, PFS filling machine with 2 robots (same process as this line: Tyvek removal, filling,
  stoppering): https://www.youtube.com/watch?v=-qN8DD8A3Do
