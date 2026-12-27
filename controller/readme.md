## Plugabble Controllers

PiFire supports four built-in controllers for HOLD mode: standard PID (`pid`),
PID Smith Predictor (`pid_sp`), Model Predictive Control (`mpc`) and
Adaptive Hybrid (`adaptive_hybrid`).
Pluggable controllers let you add future controller types alongside them.

### Implementation 

Controllers are now encapsulated in a class object, which allows you to pass configuration data into the object, for setup, and provides standard interface functions for the main control script / work cycle to call into for temperature control via the auger cycle time.

The below example is an 'empty' controller, with the basic structure required for minimum operation.  This could be adapted to create a new controller type.  Choose a unique name for the file, and place in the './controller' folder.  


```python
#!/usr/bin/env python3

"""
*****************************************
 PiFire Controller Class Object
*****************************************

 Description: Class object for the controller.

*****************************************
"""

"""
Imported Libraries
"""
import time

"""
Class Definition
"""


class Controller:
    def __init__(self, config, units, cycle_data):
        self.config = config
        self.units = units
        self.cycle_data = cycle_data

    def update(self, current):
        """
              Input:
              current :: Current temperature
        Output:
               cycle_ratio(u) :: Raw Cycle Ratio
        """
        return 0.0

    def set_target(self, set_point):
        """
            Input:
        set_point :: Temperature Target
        """
        self.set_point = set_point
        self.last_update = time.time()

    def get_config(self):
        return self.config

    def supported_functions(self):
        function_list = ["update", "set_target", "get_config"]
        return function_list
```

During the HOLD cycle, PiFire will call the 'update' function of the controller with the current temperature every N number of seconds where N is the cycle time.  The controller will do some calculations and provide the cycle ratio out.  This is the amount of time the Auger should be ON, in the cycle N.  For example, if the cycle time is 10s, and the cycle ratio is 0.5, then the Auger should be ON for 5s in the next cycle.    

```note
Important: PiFire has cycle settings that are separate from the controller, and will define the cycle time, and the min/max cycle ratios.  So if the controller provides a raw cycle ratio output of 0.1, but the minimum cycle ratio is 0.2, then the 0.2 cycle ratio will be used.
```

*Inputs:* 
- Set Point / Target (Controller.set_target(*target_temp*))
- Current Temperature (Controller.update(*current_temp*))

*Outputs:*
- Cycle Ratio (Auger On Time / Auger Off Time) (output from Controller.update())

### Control traces, replay, and MPC calibration

HOLD writes typed controller traces to PiFire's SQLite database for the selected
cook and controller session.  They retain the complete controller decision,
MPC allocation, scheduling, safety, and applied-output chain for **30 days**;
there is no controller log-path setting or parallel CSV/export format.

Select one typed session when investigating a controller decision:

```python
from controller.control_trace_replay import replay_session

report = replay_session("session-id", database_path="/path/to/pifire.db")
assert report.valid, report.issues
```

`replay_session()` reads that session through the typed datastore accessor in
insertion order and returns all precise violations rather than changing a live
controller.  A `RECORDER_GAP` makes the report invalid: it means the bounded
recorder had to discard records during a database outage, so the missing span
cannot be reconstructed.

MPC calibration likewise selects typed SQLite cook/session records through
`controller.update_mpc`; it no longer accepts production CSV logs.  Pick the
specific cook or session and database path for calibration rather than copying
or exporting trace rows.

#### Passive learning and temporary fit failures

Only the selected controller commands the grill. Eligible Hold frames from
any of the four controllers can train both MPC and Adaptive Hybrid. Changing
controllers or toggling Plateau trim doesn't erase this history. A different
installation, pit sensor or incompatible feed mapping starts a separate history.

Adaptive Hybrid estimates the fire afresh each cook. At the end of Hold it
checks learned heat response and fuel delay against temperatures it did not
train on, including the rise after fuel cuts. Only qualified dynamics carry
over. It needs confirmed auger delivery, independent fan readback and a fresh
pit sample; short or steady cooks may not provide enough information.

MPC also accounts for pellets still in transit and burning during the first
approach to temperature. With online adaptation enabled, it can use the same
qualified fuel delay, burn time, heat transfer and airflow response on the next
cook. Otherwise it starts with conservative estimates. The fire itself is never
carried over. A hot restart needs a sustained rise before braking; subsequent
setpoint changes do not restart the cold approach.

After the first approach, MPC uses the last minute of pit temperatures to
anticipate another minute of heating. This keeps a brief pause near the
target from triggering a fresh burst of fuel. The projected rise can lower
the internal target by up to 30°F. This brake releases when the pit is at
least 5°F below target or the trend predicts no excess heat. Starting near
the target or changing it clears the old trend.

Separately, MPC can correct persistent high readings by up to 5°F after
two minutes of stable readings. It uses the larger correction, never adds
them together, and never raises the requested target. When the pit runs cold,
MPC releases the steady correction without waiting for two more minutes of
stable readings. A large temperature excursion or setpoint change clears the
steady correction. Both require fresh probe
samples and independent confirmation of the auger pulses. Unconfirmed fuel,
manual fan control, changes in PWM ownership or calibration return control to
unadjusted MPC. Overshoot is still possible. The control trace records any
lowered tracking target separately from the requested temperature and identifies
the qualified fire model when one influenced the decision.

MPC's online adaptation and end-of-cook identification settings still apply
when another controller is selected. A background fit can prepare a challenger
but cannot change the controller driving the grill. Only selected MPC can
evaluate the challenger against live predictions and authorize a replacement.

Collecting observations, fitting a candidate, and activating a model are separate
states. A warm-up or numerical fit rejection retains the corpus and leaves the
incumbent model in use; it does not stop collection. Passive fitting retries when
new admitted frame evidence is available, including when bounded retention replaces
older observations without increasing the total count. Repeated requests over an
unchanged frame prefix do not repeat the same failed fit. A later completed fit
replaces the previous fit error in the learning report.

A losing forecast round resets the win streak, not the candidate. MPC can
keep evaluating the same model as new readings arrive, until a newer fit
replaces it or its evidence becomes invalid. It still takes two consecutive
winning rounds to qualify.

A fitted model that misses the pit temperature over 100 seconds puts less
weight on its estimated steady fuel rate. MPC puts that difference toward
smoothing feed changes, starting from the configured Move Suppression on
each fit. The fit uses recorded fuel delivery and warmed readings from the
same uninterrupted segment. It keeps the compensation for pellet delay
beyond the prediction window. Without enough history, MPC uses the thermal
parameters alone. The calibration tool includes
the measured error in its settings output so an imported fit uses the same
weight as an online fit.

Leading-Hold seed warm-up advances only on accepted, valid, continuous replay
frames. It has one absolute 300-second monotonic deadline, starting when warm-up
begins; rejected frames, missing frames, wall-clock changes, and partial progress
do not extend it. An unfinished countdown then reports `seed-warmup-timeout`
as a learning error, including the remaining frame count and last rejection
category when available. Grill control continues, and valid late frames can
complete warm-up and clear this error. This seed deadline is separate from a
candidate fit's history-dependent warm-up mask.

Restored and candidate MPC pairs retain the current controller's actuator
configuration, including fan authority and PWM bounds; persisted numerical model
identity does not replace those settings. Mode entry establishes the durable
cook identity before binding trajectory capture, including direct entry into Hold.

The fitter freezes its warmed observations during each bounded optimization
stage, then admits earlier warmed observations without dropping any previously
admitted rows. It tries larger additions first and backtracks only tentative
additions when their delay bound would constrain the fit. The delay bound
preserves every admitted row's warm-up history, so a trial cannot improve its
score merely by excluding observations. All attempts share one evaluation budget.
An initial fit that still needs a larger delay at its history-imposed bound
reports insufficient warm-up and waits for new frame evidence; an exact fit at
the bound remains valid.
Candidate/incumbent comparison still uses their common warmed support and the
existing effective-duration, excitation, and identifiability requirements.
`segment-warmup-incomplete` describes insufficient history for the fit attempt,
not an unfinished final interval when Stop is pressed. `warmup-mask-unstable` in
older reports describes a rejected fit whose scoring window changed during
optimization; it does not by itself mean that
the collector stopped. Storage or corpus-integrity failures remain distinct from
these recoverable fitting conditions.

#### Fan delivery evidence

MPC fan updates follow the control cadence (five seconds in the September 20
cook), independently of the 20-second auger frame. Frame and applied-output
fan values are duration-weighted means of observed settings, not the requested
or frame-start duty.

FT232H, MCP2221, and Numato EMC platforms read the relay state and programmed
PWM registers independently of their command/status caches. EMC2301 uses its
8-bit duty grid; EMC2101 decoding uses the current PWM resolution and polarity.
Normal quantization is expected. A valid readback differing from the expected
device-grid command produces a warning only: the observed value remains usable
evidence. Missing, failed, invalid, or autonomous output remains unknown.
Hardware startup boost is preserved; its bounded transient is unknown until a
fresh post-startup read. Hold refreshes readback at completed frame boundaries
even when the fan command is unchanged; active software ramps remain unknown.
Unsupported platforms do not substitute requested duty.
This certifies the programmed electrical setting, not RPM, airflow, or rotation;
no tachometer is required.

The sanitized September 20 regression retains only relative chamber readings,
setpoints, and the allowlisted replay configuration. It drives production Hold,
threaded MPC, SQLite trajectory capture, and the real fit worker with independent
quantized register readback. It is a counterfactual thermal-stream replay, not
repaired historical actuation evidence or proof of model qualification/activation.

#### Physical timing and retained readings

Mode deadlines start at actuator setup, after preflight. Clearing cook history
rotates history/metric origins without extending Prime, Startup, Reignite, or
Shutdown. Frame evidence retains the temperature's acquisition timestamp through
solver work and teardown; a retained temperature never acquires a newer timestamp
from a failed read.

Clients mark retained durations and temperatures as last reported/last known.
Returning from a hidden or suspended client requires a new receipt before timing
is current again. An ordinary acquisition gap resets probe filter history without
discarding an independently fresh cloud receipt; genuine clock discontinuities
also invalidate the device clock domain.


### User Configuration, Registering the Controller

There is a controller JSON ('./controller/controllers.json') that contains the metadata for all of the available controllers and settings information.  This allows for the user to be able to select and configure the controller via the WebUI settings page (Work Cycle Settings).

For Example (excerpt from controllers.json):

```JSON
{
    "metadata" : {
        "example" : {
            "friendly_name" : "Example Controller Name",
            "module_name" : "example",
            "image" : "",
            "description" : "This is a description of the controller.  Here we talk about what it is, how it works, and what it's based on.  We can even call out the authors, the contributors or the modules used here.  Try to provide information that will be helpful to the user.",
            "author" : "Your Name",
            "link" : "https://github.com", 
            "contributors" : ["John Doe", "Jane Doe"],
            "attributions" : ["Python Foundation", "Flask, Copyright 2023, MIT License"],
            "recommendations" : {
                "cycle" : { 
                    "cycle_ratio_max" : 0.9
                }   
            },
            "config" : [
                {
                    "option_name" : "test_option_00",
                    "option_friendly_name" : "Integer Option", 
                    "option_description" : "This is an integer option with type 'int'.  It must include min, max and step (as integers).  If you don't want to have a min or a max, you can use null instead of a number.",
                    "option_type" : "int",
                    "option_default" : 10,
                    "option_min" : 0,
                    "option_max" : 20, 
                    "option_step" : 1,
                    "hidden" : false
                },
                {
                    "option_name" : "test_option_01",
                    "option_friendly_name" : "Boolean Option", 
                    "option_description" : "This is a boolean option, which means it can be True or False.",
                    "option_type" : "bool",
                    "option_default" : true,
                    "hidden" : false
                },
                {
                    "option_name" : "test_option_02",
                    "option_friendly_name" : "Floating Point Option", 
                    "option_description" : "This is an integer option with type 'float'.  It must include min, max and step (as floats).  If you don't want to have a min or a max, you can use null instead of a number.",
                    "option_type" : "float",
                    "option_default" : 1.1,
                    "option_min" : -2,
                    "option_max" : 2, 
                    "option_step" : 0.1,
                    "hidden" : false
                },
                {
                    "option_name" : "test_option_03",
                    "option_friendly_name" : "List/Select Option", 
                    "option_description" : "This is the list or select option type.  Option_list must be populated as a list of strings.  The option_list_labels will correspond to the option_list, and will be the options displayed int he drop down.  The option_default should match an option in the option_list.",
                    "option_type" : "list",
                    "option_default" : "a",
                    "option_list" : ["a", "b", "c", "d", "e"],
                    "option_list_labels" : ["A", "B", "C", "D", "E"],
                    "hidden" : false
                },
                {
                    "option_name" : "test_option_04",
                    "option_friendly_name" : "String Option", 
                    "option_description" : "This is a string/text freeform field.",
                    "option_type" : "string",
                    "option_default" : "teststring",
                    "hidden" : false
                },
                {
                    "option_name" : "test_option_05",
                    "option_friendly_name" : "Hidden Option", 
                    "option_description" : "If the hidden flag is set, then this option will not be displayed in the settings menu.  However, a value can be set as a default, and may be used by the controller.  This is helpful if you have an option that doesn't need to be displayed in settings, but needs to be set in the configuration.",
                    "option_type" : "string",
                    "option_default" : "You can't see me.",
                    "hidden" : true
                },                
                {
                    "option_name" : "test_option_06",
                    "option_friendly_name" : "Number List Option", 
                    "option_description" : "Same as the list option above, but the values are stored as a float by default.  You'll notice that the numbers in the option_list and in the option_default are not surrounded by quotes.  However the option_list_labels are strings, so that they can be displayed properly",
                    "option_type" : "numlist",
                    "option_default" : 2,
                    "option_list" : [1, 2, 3.3, 4, -123.1],
                    "option_list_labels" : ["1", "2", "3.3", "4", "-123.1"],
                    "hidden" : false
                }
            ]
        }
    }
}
```

### Settings

The settings JSON contains the both the selected controller name and the configuration data for all controllers(under the key ['controller']).  Settings for any available controller would be managed via the WebUI settings page.  

For Example (excerpt from the stored settings — SQLite is the source of truth.
A `settings.json` appears only if someone runs `scripts/export-settings-json.py`;
it is a snapshot, never live state):

```JSON
"controller": {
    "config": {
      "pid": {
        "PB": 60.0,
        "Td": 45.0,
        "Ti": 180.0,
        "center": 0.5
      }
    },
    "selected": "pid"
  }
```

### Creating a New Controller Type

If you want to build a new controller, you will need to do two things:

1. Create the new class object (class name 'Controller') in a separate file in the './controller' folder.  Per the base example above, create that file with a unique name in the controller folder then...
2. Edit the './controller/controllers.json' metadata to provide information about the new controller, including the configuration information that would be needed for operation.  The 'key' of this controller metadata should match the filename (minus the .py extension).  

Lastly, share your work on GitHub!  If it's something you think others will want to try in the main repository, feel free to raise a pull request on the development branch!  
