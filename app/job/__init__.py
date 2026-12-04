from enum import StrEnum


# ! This has to be in sync with the functions in the jobs/handlers folder
class JobFn(StrEnum):
    # Single neuron
    CHECK_SINGLE_NEURON_COMPONENT_COMPATIBILITY = (
        "app.job.handlers.single_neuron.compatibility.check"
    )
    GENERATE_SINGLE_NEURON_SYNAPTOME = "app.job.handlers.single_neuron.synaptome.generate_synapses"
    GET_SINGLE_NEURON_CURRENT_CLAMP_PLOT_DATA = (
        "app.job.handlers.single_neuron.current_clamp_plot.get_current_clamp_plot_data"
    )
    GET_SINGLE_NEURON_MORPHOLOGY = "app.job.handlers.single_neuron.morphology.get_morphology"
    GET_SINGLE_NEURON_MORPHOLOGY_DENDROGRAM = (
        "app.job.handlers.single_neuron.morphology.get_morphology_dendrogram"
    )
    RUN_SINGLE_NEURON_CALIBRATION = "app.job.handlers.single_neuron.calibration.run"
    RUN_SINGLE_NEURON_SIMULATION = "app.job.handlers.single_neuron.simulation.run"
    RUN_SINGLE_NEURON_VALIDATION = "app.job.handlers.single_neuron.validation.run"

    # Circuit
    RUN_CIRCUIT_SIMULATION = "app.job.handlers.circuit.simulation.run"
    GET_CIRCUIT_SIMULATION_PARAMS = "app.job.handlers.circuit.simulation.get_params"
    GET_CIRCUIT_SIMULATION_BATCH_PARAMS_MAP = (
        "app.job.handlers.circuit.simulation.get_batch_params_map"
    )
    RUN_MORPHOLOGY_PACK = "app.job.handlers.circuit.morphology_pack.build"

    # Cell morphology
    RUN_SPINY_MORPHOLOGY_PACK = "app.job.handlers.cell_morphology.spiny_morphology_pack.build"

    # Simulation result
    RUN_LFP_SUMMARY = "app.job.handlers.simulation_result.lfp_summary.build"

    # obi-one tasks of single TaskConfigs
    RUN_TASK_CONFIG = "app.job.handlers.task_config.run"

    # Admin
    RECLAIM_RETIRED_CACHE = "app.job.handlers.admin.cache.reclaim"
