# Extractor Template — IBOPE Repucom

Aplicação desktop standalone (`.exe`) para localização inteligente de marcas esportivas (camisas, placas de estádio, backdrops e banners de TV) e geração automatizada de templates de recorte + datasets YOLO.

## Principais Recursos
- **100% Desktop Standalone (`Extractor_Template.exe`)**: roda localmente na estação do analista da Repucom (com auto-detecção de aceleração GPU/CPU), sem exigir servidor central nem instalação de Python.
- **Autenticação Active Directory (Grupo IBOPE)**: login via `ldap3` (`grupoibope.corp`, `10.1.0.1` + fallbacks), com cofre efêmero em RAM para credenciais SMB e conta local de contingência (`admin` / `Ibope@2026`) configurável para uso fora da VPN.
- **Processamento Multi-Marca em Tempo Real**:
  - **Motor Local ONNX (Gratuito)**: RapidOCR (PaddleOCR v4) + matching fuzzy + Feature/Logo Matching para logos de referência.
  - **Modo Híbrido (Local + Gemini)** e **Gemini Vision (Precisão Máxima)**: habilitados após configuração e teste da chave API nas Configurações, com **modal transparente de estimativa de custo (USD/BRL) e vantagens** antes da execução.
  - **Auto-Upscaling & Realce** automático para vídeos proxy de baixa resolução (ex: `240×192`).
- **Player Integrado + Varredura Ao Vivo**: timeline colorida com marcadores clicáveis por marca, overlay de bounding boxes, inspetor de frame com **ajuste fino manual da área de recorte** e painel lateral em tempo real.
- **Geração de Templates + Dataset YOLO**: recorta e salva automaticamente em `templates\<marca>_<YYYY-MM-DD>\`, com opção de exportar labels `.txt` e `classes.txt` no padrão YOLO.
- **Acesso a Servidor de Vídeos (Rede / UNC)**: campo livre nas Configurações com **Teste Real de Permissão** do usuário logado; quando aprovado, libera o botão **Carregar do Servidor** na Tela Principal.
- **Atualização Remota via GitHub**: consulta `version.json` / GitHub Releases, valida integridade SHA-256 e aplica swap seguro com backup/rollback.

## Execução em Desenvolvimento
```bat
run_dev.bat
```

## Compilar Executável `.exe`
```bat
build_exe.bat
```
O executável será gerado em `dist\Extractor_Template.exe`.

## Publicar Nova Versão no GitHub
```bash
.venv\Scripts\python.exe scripts\publish_release.py --version 1.0.1 --notes "Melhorias na extração"
```

## Testes Automatizados
```bash
.venv\Scripts\python.exe -m pytest -v
```
