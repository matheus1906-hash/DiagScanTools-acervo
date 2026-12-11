# Diag Scan Tools — acervo

Pacotes de documentos usados pelo app [Diag Scan Tools](https://github.com/matheus1906-hash/DiagScanTools).
Ficam na release `acervo` deste repositório: `acervo-NNN.bin` (arquivos concatenados) e `manifest.json`
(pacote, posição, tamanho e SHA-256 de cada documento). O app baixa só o trecho de cada documento e confere o hash.

O workflow **Acervo** roda todo dia e copia do Drive de origem o que ainda falta. Manuais e esquemas pertencem
aos respectivos fabricantes e autores.

O workflow **Importar MEGA** traz pastas do MEGA (soltos e .zip) em etapas, conforme a cota de download.

Este repositório precisa ser **público** para o app conseguir baixar os documentos.
