from silvasonic.analysis.settings import WorkerEnvSettings


class BatsEnvSettings(WorkerEnvSettings):
    """Environment configuration for the bat analysis worker."""

    INSTANCE_ID: str = "bats"
    WORKSPACE_DIR: str = "/data/bats"

    # Directory that holds the model's weights (baked into the image)
    BATS_MODEL_DIR: str = "/app/models"
