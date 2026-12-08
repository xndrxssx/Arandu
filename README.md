# Arandu - Saber Digital 📚

**Sistema de Agendamento e Gestão de Biblioteca**

Projeto desenvolvido para atender a uma demanda real do **Colégio Estadual de Tempo Integral Paulo José de Oliveira**.

---

## 👥 Integrantes da Equipe

- Francisco Sérgio Feitosa Lima Segundo (Líder do Grupo)
- Andressa Luíza Carvalho de Costa
- Adhemar Cavalcanti
- Hanah Silva e Siqueira

---

## 📖 Sobre o Projeto

O **Arandu - Saber Digital** é uma plataforma centralizada para a biblioteca escolar onde a instituição de ensino realiza a catalogação e o upload de livros digitais (PDFs e e-books), e os alunos podem pesquisar o catálogo, solicitar empréstimos/aluguéis e fazer download das obras literárias e acadêmicas.

### Principais Funcionalidades

- **Gestão de Usuários:** Cadastro de alunos e administradores com matrículas e controle de acesso.
- **Catálogo de Livros:** Cadastro completo com título, autor, ISBN, sinopse e categorias com chaves UUID universais.
- **Upload & Armazenamento Digital:** Armazenamento de arquivos digitais para download.
- **Controle de Empréstimos:** Gestão de prazos de entrega, devoluções e status (Ativo, Devolvido, Atrasado).
- **Django Admin Customizado:** Interface administrativa com relações de dependência via Inlines, filtros avançados e busca textual.

---

## 🐳 Execução Local com Docker Compose (Frontend + Backend)

> **Nota sobre a arquitetura original (Produção na AWS):**  
> Em produção, o frontend (`Arandu-UI`) **não roda em um container Docker dedicado**. O pipeline de CI/CD (GitHub Actions) gera o build estático (`vite build`), publica os arquivos no bucket **AWS S3 (`arandu-site`)** e sincroniza via **AWS SSM** para `/srv/arandu/frontend` na EC2, onde o próprio container `proxy` (Nginx) serve os arquivos estáticos diretamente em `https://arandulivros.com.br`.  
>  
> **Adaptação para execução local via Docker:** para facilitar a avaliação e execução completa do sistema com um único comando, foram adicionados `Dockerfile` (multi-stage Node + Nginx) e `nginx.conf` no diretório `Arandu-UI/` e o serviço `frontend` em `docker-compose.override.yml` — sem afetar a configuração de produção (`docker-compose.prod.yml`).

### Passo a passo para subir localmente

Certifique-se de manter as pastas `Arandu-UI/` e `projetosd_docker_2026/` lado a lado no mesmo diretório pai:

1. Acesse a pasta do backend e crie o arquivo `.env` a partir do exemplo de desenvolvimento:
   ```bash
   cd projetosd_docker_2026
   cp .env.dev.example .env
   ```
   *(No `.env`, ajuste `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` e adicione `SECRET_KEY=sua-chave-secreta-local`.)*

2. Suba os containers (PostgreSQL, MinIO S3 local, API Django e Frontend React):
   ```bash
   docker compose up -d --build projetosd_db minio minio-init web frontend
   ```

3. Execute as migrations do banco e crie um superusuário para o Django Admin:
   ```bash
   docker exec web python manage.py migrate
   docker exec -it web python manage.py createsuperuser
   ```

4. Acesse os serviços no navegador:
   - **Frontend (Arandu-UI):** `http://localhost:5173`
   - **Swagger / OpenAPI:** `http://localhost:8080/api/docs/`
   - **Django Admin (Superusuário):** `http://localhost:8080/admin/`
   - **MinIO Console (Storage S3 local):** `http://localhost:19001`
