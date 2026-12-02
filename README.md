# Clone Digital do Magno

Plataforma local completa de **Gêmeo Digital de Voz, Memória & WhatsApp** construída com `gemini-3-flash-preview` + `gemini-3.8-flash-tts`.

## Principais Recursos
1. **📱 Central WhatsApp Integrada (Zero Docker / Zero Nuvem Externa)**:
   - Clique em **📱 WhatsApp** no topo e escaneie o **QR Code** direto na tela (*WhatsApp ➔ Aparelhos Conectados ➔ Conectar um aparelho*).
   - **Auto-Atendimento em Nota de Voz Real (`ptt` Opus `.ogg`)**: Simula *"gravando áudio..."*, responde com a sua voz clonada carioca dizendo que vai avisar ao Magno e convidando a deixar recado (em texto ou em áudio!).
   - **Mural de Recados + Aviso no Seu WhatsApp**: Anota automaticamente os recados na aba **📬 Recados** e te envia um resumo escrito no seu próprio WhatsApp.
   - **Contatos Sincronizados + Disparo Manual**: Busque qualquer contato sincronizado e envie um áudio com a sua voz clonada na hora, ou escolha se quer responder todos os contatos privados ou apenas contatos marcados (grupos e status são sempre ignorados).
2. **🏖️ Sotaque Carioca + Streaming Nativo Contínuo**:
   - Streaming contínuo de PCM em chamada única (~1.2s até o 1º áudio) agendado no clock de hardware da placa de som.
3. **🛡️ 3 Níveis de Privacidade + Memória Viva + DNA de Fala**:
   - Modo `👑 Dono` (acesso total + aprende fatos novos), `🤝 Amigos & Família` e `💼 Profissional / Público` (remove CPF, contas, IRPF e saúde no código).
4. **📞 Modo Chamada Mãos-Livres (VAD) + Palco de Avatar Reativo**:
   - Conversa contínua sem clicar + retrato reativo às frequências vocais pronto para motores de lip-sync (`window.CloneAvatarHooks`).

## Como iniciar
Duplo clique em **`iniciar.bat`** (ele sobe o servidor Python e a ponte Node do WhatsApp automaticamente!) ou rode:
```powershell
.\.venv\Scripts\python.exe app.py
```
Acesse: **http://127.0.0.1:8000**
