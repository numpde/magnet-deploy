# arXiv's TeX Live 2025 package snapshot: https://info.arxiv.org/help/faq/texlive.html
# Build from stdin: the dependency installer receives no manuscript build context.
FROM docker.io/library/debian@sha256:311f7a192fd9a92b165a86b32fa3aae9005b11849bfb1db2d4fd784559ee464f

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl perl python3 unzip fontconfig ghostscript libharfbuzz-icu0 \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/usr/local/texlive/2025/bin/x86_64-linux:${PATH}" \
    HOME=/tmp TEXMFVAR=/tmp/texmf-var TEXMFCONFIG=/tmp/texmf-config \
    PYTHONDONTWRITEBYTECODE=1 LANG=C.UTF-8

RUN set -eu; \
    repository=https://texlive.info/tlnet-archive/2025/08/03/tlnet; \
    curl --fail --location --retry 3 "$repository/install-tl-unx.tar.gz" -o /tmp/install-tl.tar.gz; \
    echo '11163daa1195d02a8f2a68b968266474b71aa2014695137efb68165c16fb2afabaf306bf71f91ee8e6e08b740cf9b46a2180a5a1a2517abcd3f52f835da0682c  /tmp/install-tl.tar.gz' | sha512sum -c -; \
    mkdir /tmp/installer; \
    tar -xzf /tmp/install-tl.tar.gz -C /tmp/installer --strip-components=1; \
    printf '%s\n' \
        'selected_scheme scheme-small' \
        'TEXDIR /usr/local/texlive/2025' \
        'TEXMFLOCAL /usr/local/texlive/texmf-local' \
        'TEXMFSYSCONFIG /usr/local/texlive/2025/texmf-config' \
        'TEXMFSYSVAR /usr/local/texlive/2025/texmf-var' \
        'binary_x86_64-linux 1' \
        'instopt_adjustpath 0' \
        'tlpdbopt_install_docfiles 0' \
        'tlpdbopt_install_srcfiles 0' > /tmp/texlive.profile; \
    perl /tmp/installer/install-tl -no-interaction -repository "$repository" -profile /tmp/texlive.profile; \
    rm -rf /tmp/*

# Additional manuscript packages; scheme-small owns the standard LaTeX tools.
RUN tlmgr install biber latexmk dvisvgm tex-gyre dejavu csquotes enumitem mhchem siunitx \
        chemfig simplekv floatrow titlesec marginnote xurl biblatex cleveref standalone \
    && rm -rf /tmp/* /usr/local/texlive/2025/tlpkg/backups

# Make owns the guarded recipes inside the runtime container as well.
RUN apt-get update && apt-get install -y --no-install-recommends make \
    && rm -rf /var/lib/apt/lists/*
