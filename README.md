# EZTV Torrent Downloader

Aplicação Windows (`.exe`) que acede a `https://eztvx.to`, pesquisa torrents de séries que começam pelo prefixo indicado (ex: `"The Curse of Oak Island S14"`) e descarrega automaticamente o ficheiro `.torrent` mais atual para a pasta configurada (por defeito `d:\PARTILHA\BiglyBT\torrent_in`).

## Executável

O ficheiro pronto a usar é gerado na raiz do projeto:
- `EZTVDownloader.exe`

Pode copiar `EZTVDownloader.exe` para qualquer pasta — não precisa de Python instalado.

## Como usar

### 1. Modo Gráfico (Interface Desktop)
Faça duplo clique em `EZTVDownloader.exe`:
- **Pasta de Destino**: vem pré-configurada com `d:\PARTILHA\BiglyBT\torrent_in` (pode alterar em *Procurar...*). A pasta é criada automaticamente se não existir.
- **Séries Escolhidas (Prefixos)**: introduza o prefixo da série até à temporada ou episódio (ex.: `The Curse of Oak Island S14` ou `The Curse of Oak Island S01E23`) e clique em **Adicionar** para guardar na sua lista.
- **Filtro aberto (fornecedor/texto)**: campo livre acima da tabela de resultados (ex.: `MeGusta`, `AFG`, `MeGusta 1080p`). Filtra os resultados exibidos em tempo real e é aplicado também ao clicar em **Baixar Mais Atual**.
- **Pesquisar Prefixo**: lista todos os torrents encontrados no `eztvx.to` que começam por esse prefixo (incluindo temporadas/episódios antigos), ordenados do mais atual para o mais antigo.
- **Baixar Selecionados na Tabela**: clique nas linhas desejadas para marcar/desmarcar (`☑` / `☐`) ou use **Selecionar Todos** / **Limpar Seleção**. Apenas os torrents marcados com `☑` serão baixados (com confirmação quando houver mais do que 1 ficheiro).
- **Baixar Mais Atual (Prefixo Atual)**: descarrega imediatamente o `.torrent` mais recente para a pasta de destino.
- **Baixar Mais Atual (Todas as Séries)**: percorre toda a sua lista de séries e descarrega o `.torrent` mais recente de cada uma.
- **Ignorar torrents já baixados (histórico)**: evita voltar a descarregar o mesmo torrent (útil se o BiglyBT apagar/mover o `.torrent` após importá-lo).

### 2. Modo Linha de Comandos / Agendador de Tarefas (Task Scheduler)
Também pode executar `EZTVDownloader.exe` automaticamente com argumentos:

```bat
REM Baixar o torrent mais atual de uma série específica para a pasta padrão (d:\PARTILHA\BiglyBT\torrent_in)
EZTVDownloader.exe "The Curse of Oak Island S14"

REM Especificar outra pasta de destino e filtro de qualidade
EZTVDownloader.exe --prefix "The Curse of Oak Island S14" --dest "d:\PARTILHA\BiglyBT\torrent_in" --quality 1080p

REM Especificar episódio exato e filtrar por fornecedor (ex: MeGusta)
EZTVDownloader.exe --prefix "The Curse of Oak Island S14E01" --filter "MeGusta" --dest "d:\PARTILHA\BiglyBT\torrent_in"

REM Baixar o mais atual de TODAS as séries guardadas no config.json, ignorando os já baixados
EZTVDownloader.exe --all --skip-downloaded

REM Apenas listar os torrents encontrados sem descarregar
EZTVDownloader.exe --prefix "The Curse of Oak Island S14" --list
```

Os registos de execução em modo CLI são guardados em `eztv_downloader.log` junto ao executável.

## Ficheiros gerados
- `config.json`: guarda a pasta de destino, site, filtro de qualidade e lista de séries.
- `history.json`: guarda o histórico de hashes já descarregados.

## Recompilar o `.exe`
Se alterar o código Python, basta executar `build.bat`.
