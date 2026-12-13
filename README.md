# Recuperador USB para Windows

MVP de recuperação por **file carving**, com interface gráfica em português, leitura somente-leitura de discos físicos, listagem de candidatos antes da gravação, seleção individual, pasta de destino, cancelamento e barra de progresso.

## Fluxo de uso

1. Selecione a unidade física e clique em **Varrer e listar arquivos**. Essa etapa não grava arquivos no destino.
2. Confira os candidatos listados, selecione um ou mais itens e escolha a pasta de destino em outro disco.
3. Clique em **Recuperar selecionados**. A origem será lida novamente somente para os itens escolhidos.

A leitura de offsets é alinhada em setores de 512 bytes, porque `PhysicalDrive` pode rejeitar seeks e leituras não alinhadas com `[Errno 22] Invalid argument`. Falhas de setores são registradas como aviso e a varredura tenta continuar; um candidato com leitura parcial é marcado como incompleto.

## Recursos adicionais

- A varredura rápida procura somente as assinaturas, sem ler novamente o conteúdo completo de cada candidato. Isso reduz bastante o tempo em pendrives com muitas imagens.
- O filtro permite selecionar `Todos`, `.jpg`, `.png`, `.pdf`, `.zip`, `.docx`, `.xlsx`, `.pptx`, `.xls` ou `.mp4`.
- A opção **Recuperar automaticamente durante a varredura** grava cada candidato assim que ele é encontrado, sem esperar a leitura total e sem seleção manual. O destino precisa ser informado antes do início.
- Arquivos Office modernos são diferenciados pelo conteúdo e salvos como `.docx`, `.xlsx` ou `.pptx`; o ZIP é validado antes de ser salvo.
- Cabeçalhos `PK` internos de arquivos ZIP/Office são deduplicados em uma janela de 64 MB e o registro EOCD completo é usado para delimitar o arquivo. Isso evita gerar milhares de cópias sobrepostas do mesmo ZIP.
- A coluna **Título/metadado** é preenchida quando existe título embutido no PDF, propriedades de documentos Office em ZIP e alguns metadados textuais de imagens. Isso não significa recuperação do nome original: em file carving, o nome e a pasta apagados normalmente não podem ser reconstruídos.

## Limites técnicos

Este MVP procura assinaturas e marcadores finais de JPEG, PNG, PDF, ZIP/Office e MP4/MOV. Ele não implementa ainda análise completa de NTFS/FAT/exFAT, reconstrução de diretórios, recuperação de nomes originais, RAID, SSD com TRIM, nem arquivos fragmentados. Portanto, não deve ser apresentado como equivalente forense ao Recoverit, R-Studio ou PhotoRec.

A chance de recuperação depende de os blocos não terem sido sobrescritos. Interrompa o uso do pendrive e nunca grave os resultados na própria unidade de origem.

## Executar em modo de desenvolvimento

```powershell
python recovery_app.py
```

No Windows, o acesso a `\\.\PhysicalDriveN` normalmente requer execução como administrador. O aplicativo não grava na origem.

## Gerar executável Windows

No Windows 10/11 com Python 3.11+:

```powershell
py -m pip install --upgrade pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed --name RecuperadorUSB recovery_app.py
```

O executável será criado em `dist\RecuperadorUSB.exe`.

## Gerar instalador

Instale o Inno Setup 6 e execute:

```powershell
iscc installer.iss
```

O instalador será criado em `installer-output`.

## Teste seguro

Para validar sem usar uma unidade real, crie uma imagem binária contendo uma foto/arquivo de teste, adapte temporariamente `list_devices()` para retornar o caminho da imagem e confirme que os arquivos são salvos em outra pasta. Não use uma imagem de disco de produção sem cópia.
