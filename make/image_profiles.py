"""Name the fixed profiles and native target consumed by builds and startup."""

RUNNER_TARGET = "cpu-x86_64"

PROFILES = {
    'provider-default': ('provider', 'default'),
    'provider-proart': ('provider', 'proart'),
    'runner-e01-cpu': ('runner', 'e_01_jvae_nmrexp'),
    'runner-e02-cpu': ('runner', 'e_02_ch_nmrexp'),
    'runner-g01-cpu': ('runner', 'g_01_nmr_forward'),
}
