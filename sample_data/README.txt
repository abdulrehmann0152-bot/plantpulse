PlantPulse sample files for the Test Pump (the default pump of My Equipment)
==============================================================================
All three are generated from the validated model by tools/make_sample_data.py, so they obey the physics of a pump and its pipeline.
Upload them under Monitor, "Upload a CSV file". The dates are DD/MM/YYYY and the columns have ordinary names: nothing needs editing.

pump_wear_consistent.csv
    The pump curve falls by 14% over 25 days. The flow falls along with the head, as it must.
    Expected: ACTION NEEDED, head below the pump curve while the pipeline matches the model (pump wear or similar).
    Two traps, as in the first test file: a flow of 350 m3/h on 10/11 (beyond the datasheet curve, so shown but not used) and a missing head on 15/11 (rejected with its reason).

pump_throttled_consistent.csv
    A valve is closed gradually: the extra loss grows to about SigmaK +40. The flow falls and the head rises.
    Expected: ACTION NEEDED, head above the system curve while the pump matches its curve (extra resistance), with the equivalent extra SigmaK.
    The same two traps.

pump_healthy_with_power_and_suction.csv
    A healthy pump with a motor power column and an absolute suction pressure column in bar.
    Expected: HEALTHY. Under "Pump alert levels and data checks" enter NPSH required = 4.5 m: the NPSH available is about 8 m, so the margin is about +3.5 m.
    The "Health details" tab shows the overall efficiency and the specific energy.

The original test file (head falling while the flow stays at about 290 m3/h) is NOT consistent with either cause: the readings sit below both curves.
PlantPulse calls that an instrument problem (DATA QUALITY), which is the correct engineering verdict.
