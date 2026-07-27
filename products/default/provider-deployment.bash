# The product owns the topology facts that generic deployment operations consume.
declare_provider_capability \
    runner-e01 \
    runner-session-e01 \
    models/e_01_jvae_nmrexp/provider/provider.compose.yml \
    models/e_01_jvae_nmrexp/provider/provider-check.compose.yml

declare_provider_capability_inputs \
    capabilities/e01.toml \
    models/e_01_jvae_nmrexp/provider/e01.toml.example \
    E01_BINDING_CONFIG_PATH \
    openai-chat-completions.d \
    secrets/openai-chat-completions.d/10-remote.toml.example \
    INTERPRETER_CONFIG_PATH
