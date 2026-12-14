use crate::{
    localtest::{Outcome, Runner, Target, path_absolute, path_relative, project_name, ssh_alias},
    style,
};
use eframe::egui::{self, RichText};
use std::time::Duration;

const STATUS_FOOTER: &str =
    "Service active means the companion is running; app readiness appears in localtest logs NAME.";
const ARGUMENT_HELP: &str =
    "One argument per line. Empty lines are skipped; spaces, quotes, and flags are literal.";

#[derive(Default)]
pub struct Console {
    runner: Runner,
    active: Option<Active>,
    reveal: Option<Page>,
    projects: Projects,
    jobs: Jobs,
    diagnostics: Diagnostics,
}

impl Console {
    pub fn projects(&mut self, ui: &mut egui::Ui) {
        self.poll(ui.ctx());
        let runtime = &self.diagnostics.project_distro;
        if cfg!(windows) {
            ui.weak(if runtime.is_empty() {
                "Ubuntu in WSL · Default distribution (change in Diagnostics)".to_owned()
            } else {
                format!("Ubuntu in WSL · {runtime} (change in Diagnostics)")
            });
        } else {
            ui.weak("Native Linux runtime");
        }
        if self.projects.refresh && !self.runner.busy() {
            self.load_projects(ui.ctx());
        }
        self.running(ui, Page::Projects);
        let ready = !self.runner.busy();
        let mut refresh = false;
        ui.horizontal_wrapped(|ui| {
            ui.label(RichText::new("Registered projects").strong());
            refresh = button(ui, ready, "Refresh projects");
        });
        let request = self.projects.show(ui, ready);
        if refresh {
            self.load_projects(ui.ctx());
        } else if let Some(request) = request {
            self.start(ui.ctx(), Page::Projects, self.project_target(), request);
        }
    }

    pub fn jobs(&mut self, ui: &mut egui::Ui, default_host: &str) {
        self.poll(ui.ctx());
        self.running(ui, Page::Jobs);
        if let Some((host, request)) = self.jobs.show(ui, default_host, !self.runner.busy()) {
            self.start(ui.ctx(), Page::Jobs, Target::Coder(host), request);
        }
    }

    pub fn diagnostics(&mut self, ui: &mut egui::Ui) {
        self.poll(ui.ctx());
        self.running(ui, Page::Diagnostics);
        let (doctor, changed_project_distro) = self.diagnostics.show(ui, !self.runner.busy());
        if changed_project_distro {
            self.projects = Projects::default();
        }
        if let Some(target) = doctor {
            self.start(
                ui.ctx(),
                Page::Diagnostics,
                target,
                Request::new("Doctor", ["doctor"]),
            );
        }
    }

    fn project_target(&self) -> Target {
        if cfg!(windows) {
            Target::Wsl(self.diagnostics.project_distro.clone())
        } else {
            Target::Local
        }
    }

    fn load_projects(&mut self, ctx: &egui::Context) {
        self.projects.refresh = false;
        self.projects.list = ProjectList::Loading;
        self.start(
            ctx,
            Page::Projects,
            self.project_target(),
            Request::new("Refresh projects", ["status"]).then(Finish::List),
        );
    }

    fn start(&mut self, ctx: &egui::Context, page: Page, target: Target, request: Request) {
        let Request {
            title,
            args,
            finish,
        } = request;
        let destination = match &target {
            Target::Local => "Native Linux".to_owned(),
            Target::Wsl(distro) if distro.is_empty() => "Default WSL distribution".to_owned(),
            Target::Wsl(distro) => format!("WSL: {distro}"),
            Target::Coder(host) => host.clone(),
        };
        let active = Active {
            page,
            title,
            destination,
            finish,
        };
        self.reveal = Some(page);
        match self.runner.start(ctx, target, args) {
            Ok(()) => self.active = Some(active),
            Err(output) => self.complete(
                active,
                Outcome {
                    success: false,
                    output,
                },
            ),
        }
        ctx.request_repaint();
    }

    fn poll(&mut self, ctx: &egui::Context) {
        if let Some(outcome) = self.runner.poll()
            && let Some(active) = self.active.take()
        {
            self.complete(active, outcome);
        }
        if self.runner.busy() {
            ctx.request_repaint_after(Duration::from_millis(150));
        }
    }

    fn complete(&mut self, active: Active, outcome: Outcome) {
        let Active {
            page,
            title,
            destination,
            finish,
        } = active;
        let mut report = Report {
            title,
            destination,
            outcome,
        };
        match finish {
            Finish::List => {
                self.projects.finish_list(report);
                return;
            }
            Finish::Register(name) if report.outcome.success => {
                self.projects.register = Register::default();
                self.projects.select = name;
                self.projects.actions = ProjectActions::default();
                self.projects.refresh = true;
            }
            Finish::Lifecycle => self.projects.refresh = true,
            Finish::Queue if report.outcome.success => {
                if let Some(id) = queued_job_id(&report.outcome.output) {
                    self.jobs.latest = Some(JobReceipt {
                        host: report.destination.clone(),
                        id,
                    });
                }
            }
            Finish::Run { subject } => {
                if let Some(id) = running_job_id(&report.outcome.output, &subject) {
                    self.jobs.latest = Some(JobReceipt {
                        host: report.destination.clone(),
                        id: id.to_owned(),
                    });
                }
                if !report.outcome.success {
                    report.title.push_str(" · check result before trying again");
                }
            }
            _ => {}
        }
        *match page {
            Page::Projects => &mut self.projects.report,
            Page::Jobs => &mut self.jobs.report,
            Page::Diagnostics => &mut self.diagnostics.report,
        } = Some(report);
    }

    fn running(&mut self, ui: &mut egui::Ui, page: Page) {
        if self.reveal == Some(page) {
            self.reveal = None;
            ui.scroll_to_cursor(Some(egui::Align::Min));
        }
        if let Some(active) = &self.active {
            ui.label(format!(
                "Running: {} · {}",
                active.title, active.destination
            ));
            ui.weak("Wait for this command to finish before starting another.");
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Page {
    Projects,
    Jobs,
    Diagnostics,
}

enum Finish {
    Report,
    List,
    Register(String),
    Lifecycle,
    Queue,
    Run { subject: String },
}

struct Active {
    page: Page,
    title: String,
    destination: String,
    finish: Finish,
}

struct Request {
    title: String,
    args: Vec<String>,
    finish: Finish,
}

impl Request {
    fn new<'a>(title: impl Into<String>, args: impl IntoIterator<Item = &'a str>) -> Self {
        Self {
            title: title.into(),
            args: args.into_iter().map(str::to_owned).collect(),
            finish: Finish::Report,
        }
    }

    fn then(mut self, finish: Finish) -> Self {
        self.finish = finish;
        self
    }

    fn option(&mut self, flag: &str, value: &str) {
        if !value.is_empty() {
            // An equals-form option preserves even a value that looks like a CLI flag.
            self.args.push(format!("{flag}={value}"));
        }
    }
}

struct Report {
    title: String,
    destination: String,
    outcome: Outcome,
}

impl Report {
    fn show(&self, ui: &mut egui::Ui, salt: &str) {
        style::surface(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label(RichText::new(&self.title).strong());
                ui.weak(&self.destination);
                if !self.outcome.output.is_empty() && ui.button("Copy output").clicked() {
                    ui.ctx().copy_text(self.outcome.output.clone());
                }
            });
            if self.outcome.success {
                ui.weak("Command completed.");
            } else {
                error(ui, "Command reported an error.");
            }
            if self.outcome.output.trim().is_empty() {
                ui.weak("No command output.");
            } else {
                egui::ScrollArea::vertical()
                    .id_salt(salt)
                    .max_height(240.0)
                    .show(ui, |ui| {
                        let label = ui.label("Command output");
                        let mut text = self.outcome.output.as_str();
                        ui.add(
                            egui::TextEdit::multiline(&mut text)
                                .font(egui::TextStyle::Monospace)
                                .desired_rows(1)
                                .desired_width(f32::INFINITY),
                        )
                        .labelled_by(label.id);
                    });
            }
        });
    }
}

struct ProjectRow {
    name: String,
    state: String,
    url: String,
    is_preview: bool,
    mirror: String,
}

fn parse_projects(output: &str) -> Option<Vec<ProjectRow>> {
    let mut has_footer = false;
    let mut rows = Vec::new();
    for line in output.lines() {
        if line == STATUS_FOOTER {
            has_footer = true;
            continue;
        }
        let Some((name, details)) = line.split_once(": ") else {
            continue;
        };
        if !project_name(name) {
            continue;
        }
        let Some((state, location)) = details.split_once(" | ") else {
            continue;
        };
        let (url, mirror) = location.split_once(" | /")?;
        rows.push(ProjectRow {
            name: name.to_owned(),
            state: state.to_owned(),
            url: url.to_owned(),
            is_preview: http_preview(url),
            mirror: format!("/{mirror}"),
        });
    }
    (has_footer || !rows.is_empty()).then_some(rows)
}

enum ProjectList {
    Unloaded,
    Loading,
    Ready(Vec<ProjectRow>),
    Failed(Report),
}

struct Projects {
    list: ProjectList,
    refresh: bool,
    select: String,
    actions: ProjectActions,
    register: Register,
    report: Option<Report>,
}

impl Default for Projects {
    fn default() -> Self {
        Self {
            list: ProjectList::Unloaded,
            refresh: true,
            select: String::new(),
            actions: ProjectActions::default(),
            register: Register::default(),
            report: None,
        }
    }
}

impl Projects {
    fn finish_list(&mut self, mut report: Report) {
        if report.outcome.success {
            if let Some(rows) = parse_projects(&report.outcome.output) {
                if !rows.iter().any(|row| row.name == self.select) {
                    self.select.clear();
                    if let Some(first) = rows.first() {
                        self.select.clone_from(&first.name);
                    }
                    self.actions = ProjectActions::default();
                }
                self.list = ProjectList::Ready(rows);
                return;
            }
            report.title = "Could not read the project list".to_owned();
            report.outcome.success = false;
        }
        self.list = ProjectList::Failed(report);
    }

    fn show(&mut self, ui: &mut egui::Ui, ready: bool) -> Option<Request> {
        match &self.list {
            ProjectList::Unloaded => {
                ui.weak("Project list has not loaded yet.");
            }
            ProjectList::Loading => {
                ui.weak("Reading projects and service states…");
            }
            ProjectList::Failed(report) => report.show(ui, "project-list-error"),
            ProjectList::Ready(rows) if rows.is_empty() => {
                ui.label("No projects registered in this runtime.");
            }
            ProjectList::Ready(rows) => style::surface(ui, |ui| {
                let label = ui.label("Selected project");
                let selection = egui::ComboBox::from_id_salt("project-select")
                    .selected_text(self.select.as_str())
                    .show_ui(ui, |ui| {
                        for row in rows {
                            if ui
                                .selectable_label(row.name == self.select, row.name.as_str())
                                .clicked()
                            {
                                return Some(row.name.as_str());
                            }
                        }
                        None
                    });
                selection.response.labelled_by(label.id);
                if let Some(Some(name)) = selection.inner
                    && name != self.select
                {
                    self.select = name.to_owned();
                    self.actions = ProjectActions::default();
                }
                if let Some(row) = rows.iter().find(|row| row.name == self.select) {
                    ui.horizontal_wrapped(|ui| {
                        ui.label("Service:");
                        ui.label(RichText::new(&row.state).strong());
                        ui.weak("Service state does not indicate app readiness.");
                    });
                    ui.horizontal_wrapped(|ui| {
                        ui.label(format!("Preview URL: {}", row.url));
                        if row.is_preview {
                            ui.hyperlink_to("Open preview", &row.url);
                        }
                    });
                    ui.label(format!("Local mirror: {}", row.mirror));
                }
            }),
        }

        if let Some(report) = &self.report {
            report.show(ui, "project-output");
        }
        let mut request = None;
        if let ProjectList::Ready(rows) = &self.list
            && rows.iter().any(|row| row.name == self.select)
        {
            request = ui
                .add_enabled_ui(ready, |ui| self.actions.show(ui, &self.select, ready))
                .inner;
        }
        ui.separator();
        egui::CollapsingHeader::new("Register a project")
            .default_open(matches!(&self.list, ProjectList::Ready(rows) if rows.is_empty()))
            .show(ui, |ui| {
                style::surface(ui, |ui| {
                    let registration = ui
                        .add_enabled_ui(ready, |ui| self.register.show(ui, ready))
                        .inner;
                    if registration.is_some() {
                        request = registration;
                    }
                });
            });
        request
    }
}

#[derive(Default)]
struct Register {
    name: Field,
    workspace: Field,
    remote: Field,
    host: Field,
    mirror: Field,
    url: Field,
    port: Field,
    ignores: Field,
    setup: Field,
    start: Field,
    stop: Field,
    restart: bool,
    submitted: bool,
}

impl Register {
    fn show(&mut self, ui: &mut egui::Ui, ready: bool) -> Option<Request> {
        let help = ui.weak("Register a one-way source mirror. Coder is authoritative; registration does not start the app.");
        let submitted = self.submitted;
        let name = self
            .name
            .line(ui, "Project name (required)", submitted, name_error);
        let workspace = self
            .workspace
            .line(ui, "Coder workspace (required)", submitted, |s| {
                invalid(
                    ssh_alias(s.trim()),
                    "Enter the Coder workspace name without spaces or a leading dash.",
                )
            });
        let remote = self.remote.line(
            ui,
            "Coder source directory (required)",
            submitted,
            absolute_error,
        );
        ui.weak("Use the absolute Linux path of the source checkout inside Coder.");

        egui::CollapsingHeader::new("Advanced registration options")
            .open((submitted && !self.advanced_valid()).then_some(true))
            .show(ui, |ui| {
                self.host.line(ui, "SSH alias override", submitted, optional_alias_error);
                ui.weak("When blank, uses WORKSPACE.coder in the local runtime’s SSH configuration.");
                self.mirror.line(ui, "Local mirror directory", submitted, mirror_error);
                ui.weak("Choose a new or empty Linux directory. Defaults to ~/localtest/NAME.");
                self.url.line(ui, "Local preview URL", submitted, url_error);
                self.port.line(ui, "Local port", submitted, port_error);
                ui.weak("Leave blank to choose an unused profile port starting at 3000.");
                self.ignores.area(ui, "Additional ignore patterns", submitted);
                ui.weak("One pattern per line. Add any local secret or data paths not already ignored.");
                self.setup.area(ui, "Setup script", submitted);
                self.start.area(ui, "Foreground start script", submitted);
                self.stop.area(ui, "Stop / cleanup script", submitted);
                ui.weak("Scripts run as trusted local Bash code in the mirror. Leave start blank for Node autodetection.");
                ui.checkbox(&mut self.restart, "Restart on source changes (for apps without hot reload)");
            });
        if !primary(ui, ready, "Register project") {
            return None;
        }
        self.submitted = true;
        ui.ctx().request_repaint();
        if name && workspace && remote && self.advanced_valid() {
            Some(self.request())
        } else {
            help.scroll_to_me(Some(egui::Align::Min));
            None
        }
    }

    fn advanced_valid(&self) -> bool {
        optional_alias_error(self.host.get()).is_none()
            && mirror_error(self.mirror.get()).is_none()
            && url_error(self.url.get()).is_none()
            && port_error(self.port.get()).is_none()
            && [&self.ignores, &self.setup, &self.start, &self.stop]
                .iter()
                .all(|field| text_error(field.get()).is_none())
    }

    fn request(&self) -> Request {
        let name = self.name.get().trim();
        let mut request = Request::new(format!("Register project: {name}"), ["add", name])
            .then(Finish::Register(name.to_owned()));
        for (flag, value) in [
            ("--workspace", self.workspace.get().trim()),
            ("--remote", self.remote.get()),
            ("--host", self.host.get().trim()),
            ("--local", self.mirror.get()),
            ("--url", self.url.get().trim()),
            ("--port", self.port.get().trim()),
            ("--setup", self.setup.get()),
            ("--start", self.start.get()),
            ("--stop", self.stop.get()),
        ] {
            request.option(flag, value);
        }
        for pattern in argument_lines(self.ignores.get()) {
            request.option("--ignore", pattern);
        }
        if self.restart {
            request.args.push("--restart-on-change".to_owned());
        }
        request
    }
}

#[derive(Default)]
struct ProjectActions {
    broker: Field,
    enable_attempted: bool,
    run: ActionForm,
    register: ActionForm,
    cwd: Field,
}

#[derive(Default)]
struct ActionForm {
    name: Field,
    text: Field,
    submitted: bool,
}

impl ProjectActions {
    fn show(&mut self, ui: &mut egui::Ui, project: &str, ready: bool) -> Option<Request> {
        let mut request = None;
        ui.separator();
        ui.label(RichText::new("Project operations").strong());
        ui.horizontal_wrapped(|ui| {
            for (label, args) in [
                ("App status", &["run", project, "status"][..]),
                ("Recent logs", &["run", project, "journal", "80"][..]),
                ("Sync status", &["sync-status", project][..]),
                ("Config path", &["config", project][..]),
            ] {
                if button(ui, ready, label) {
                    request = Some(Request::new(
                        format!("{label}: {project}"),
                        args.iter().copied(),
                    ));
                }
            }
        });
        if button(ui, ready, "Start / restart app") {
            request = Some(
                Request::new(format!("Start app: {project}"), ["start", project])
                    .then(Finish::Lifecycle),
            );
        }
        ui.weak("Starting enables the app service at login and restarts it if already running.");

        egui::CollapsingHeader::new("Command bridge").show(ui, |ui| {
            ui.weak("The outbound command bridge is independent of the app service.");
            if button(ui, ready, "Bridge status") {
                request = Some(Request::new(format!("Bridge status: {project}"), ["bridge", "status", project]));
            }
            let valid = self.broker.line(ui, "Broker path in Coder", self.enable_attempted, |s| {
                if s.is_empty() { None } else { absolute_error(s) }
            });
            ui.weak("Enter the absolute path to companion/remote.py inside Coder the first time. Leave blank to reuse a saved path.");
            if button(ui, ready, "Enable / reload bridge") {
                self.enable_attempted = true;
                ui.ctx().request_repaint();
                if valid {
                    let mut enable = Request::new(format!("Enable bridge: {project}"), ["bridge", "enable", project]);
                    enable.option("--broker", self.broker.get());
                    request = Some(enable);
                }
            }
        });
        egui::CollapsingHeader::new("Run a named action locally").show(ui, |ui| {
            let form = &mut self.run;
            let name = form
                .name
                .line(ui, "Action to run", form.submitted, name_error);
            let args = form.text.area(ui, "Action arguments", form.submitted);
            ui.weak(ARGUMENT_HELP);
            if button(ui, ready, "Run locally") {
                form.submitted = true;
                ui.ctx().request_repaint();
                if name && args {
                    let action = form.name.get().trim();
                    request = Some(Request::new(
                        format!("Run locally: {project}/{action}"),
                        ["run", project, action]
                            .into_iter()
                            .chain(argument_lines(form.text.get())),
                    ));
                }
            }
        });
        egui::CollapsingHeader::new("Register a named action").show(ui, |ui| {
            let form = &mut self.register;
            let name = form.name.line(ui, "Action name", form.submitted, |s| {
                name_error(s).or_else(|| invalid(!matches!(s.trim(), "status" | "journal"), "Built-in action names are reserved."))
            });
            let cwd = self.cwd.line(ui, "Working directory", form.submitted, |s| {
                invalid(s.is_empty() || path_relative(s), "Use a path relative to the mirror without parent components (..).")
            });
            ui.weak("Leave the working directory blank to use the project root.");
            let command = form.text.edit(ui, "Bash command (required)", 3, form.submitted, |s| {
                text_error(s).or_else(|| invalid(!s.trim().is_empty(), "Enter the trusted local command to register."))
            });
            ui.weak("A saved name replaces its previous command. Preserve positional arguments with \"$@\"; never evaluate arguments as code.");
            ui.weak("Reload the bridge after saving to advertise the action in Coder.");
            if button(ui, ready, "Save named action") {
                form.submitted = true;
                ui.ctx().request_repaint();
                if name && cwd && command {
                    let action = form.name.get().trim();
                    let mut save = Request::new(format!("Save action: {project}/{action}"), ["action", project, action]);
                    save.option("--command", form.text.get());
                    save.option("--cwd", self.cwd.get());
                    request = Some(save);
                }
            }
        });
        egui::CollapsingHeader::new("Stop app or disable bridge").show(ui, |ui| {
            ui.weak("Stopping disables the app service at login and pauses sync; the local mirror and data are preserved.");
            if button(ui, ready, "Stop app") {
                request = Some(Request::new(format!("Stop app: {project}"), ["stop", project]).then(Finish::Lifecycle));
            }
            ui.weak("Disabling the bridge stops requests from Coder without stopping the app.");
            if button(ui, ready, "Disable bridge") {
                request = Some(Request::new(format!("Disable bridge: {project}"), ["bridge", "disable", project]));
            }
        });
        request
    }
}

#[derive(Clone, Copy)]
enum JobAction {
    Status,
    Run,
    Queue,
    Result,
    Cancel,
}

struct JobReceipt {
    host: String,
    id: String,
}

struct Jobs {
    host: Field,
    project: Field,
    action: Field,
    args: Field,
    timeout: Field,
    expires: Field,
    job_id: Field,
    tried: Option<JobAction>,
    latest: Option<JobReceipt>,
    report: Option<Report>,
}

impl Default for Jobs {
    fn default() -> Self {
        Self {
            host: Field::default(),
            project: Field::default(),
            action: Field::default(),
            args: Field::default(),
            timeout: Field::new("600"),
            expires: Field::new("3600"),
            job_id: Field::default(),
            tried: None,
            latest: None,
            report: None,
        }
    }
}

impl Jobs {
    fn show(
        &mut self,
        ui: &mut egui::Ui,
        default_host: &str,
        ready: bool,
    ) -> Option<(String, Request)> {
        ui.weak("Run requires an online Ubuntu bridge. Queue is explicit and can run after reconnection. Jobs are never replayed automatically.");
        ui.weak("Arguments and action output are recorded in Coder. Do not send secrets.");
        if let Some(report) = &self.report {
            report.show(ui, "coder-output");
        }
        let mut command = None;
        style::surface(ui, |ui| command = self.form(ui, default_host, ready));
        command
    }

    fn form(
        &mut self,
        ui: &mut egui::Ui,
        default_host: &str,
        ready: bool,
    ) -> Option<(String, Request)> {
        let host = self
            .host
            .line(ui, "Coder SSH alias", self.tried.is_some(), |s| {
                invalid(
                    ssh_alias(effective_host(s, default_host)),
                    "Enter a valid SSH alias from your desktop’s SSH configuration.",
                )
            });
        if !default_host.trim().is_empty() {
            ui.weak(format!(
                "When blank, uses the configured browser-sharing alias: {}",
                default_host.trim()
            ));
        }

        let submitting = matches!(self.tried, Some(JobAction::Run | JobAction::Queue));
        let project = self.project.line(
            ui,
            "Project name",
            submitting || matches!(self.tried, Some(JobAction::Status)),
            name_error,
        );
        let mut selected = button(ui, ready, "Bridge status").then_some(JobAction::Status);
        ui.weak("Check status to see which actions the Ubuntu bridge advertises.");
        ui.separator();
        ui.label(RichText::new("Send an action").strong());
        let action = self.action.line(ui, "Named action", submitting, name_error);
        let args = self.args.area(ui, "Action arguments", submitting);
        ui.weak(ARGUMENT_HELP);
        let timeout = self
            .timeout
            .line(ui, "Action timeout (seconds)", submitting, timeout_error);
        ui.weak("1–1800 seconds, for both Run and Queue.");
        if primary(ui, ready, "Run now") {
            selected = Some(JobAction::Run);
        }
        let expires = egui::CollapsingHeader::new("Queue for later")
            .show(ui, |ui| {
                ui.weak("Use only when you want the action to execute later if Ubuntu is offline.");
                let expires = self.expires.line(
                    ui,
                    "Queue expiry (seconds)",
                    matches!(self.tried, Some(JobAction::Queue)),
                    expiry_error,
                );
                ui.weak("1–86400 seconds. The request expires if it is not started in time.");
                if button(ui, ready, "Queue action") {
                    selected = Some(JobAction::Queue);
                }
                expires
            })
            .body_returned
            .unwrap_or(false);

        ui.separator();
        ui.label(RichText::new("Look up a job").strong());
        if let Some(receipt) = &self.latest {
            ui.label(format!(
                "Last captured ID on {}: {}",
                receipt.host, receipt.id
            ));
            ui.horizontal_wrapped(|ui| {
                if button(ui, ready, "Use captured job ID and alias") {
                    self.job_id.value.clone_from(&receipt.id);
                    self.host.value.clone_from(&receipt.host);
                    ui.ctx().request_repaint();
                }
                if ui.button("Copy job ID").clicked() {
                    ui.ctx().copy_text(receipt.id.clone());
                }
            });
        }
        let job = self.job_id.line(
            ui,
            "Job ID",
            matches!(self.tried, Some(JobAction::Result | JobAction::Cancel)),
            |s| {
                invalid(
                    valid_job_id(s.trim()),
                    "Enter the 32-character hexadecimal ID reported by the broker.",
                )
            },
        );
        if button(ui, ready, "Get result") {
            selected = Some(JobAction::Result);
        }
        egui::CollapsingHeader::new("Cancel a pending job").show(ui, |ui| {
            ui.weak("Cancellation cannot stop a job that has already started or undo its effects.");
            if button(ui, ready, "Cancel pending job") {
                selected = Some(JobAction::Cancel);
            }
        });

        let selected = selected?;
        self.tried = Some(selected);
        ui.ctx().request_repaint();
        let valid = match selected {
            JobAction::Status => project,
            JobAction::Run => project && action && args && timeout,
            JobAction::Queue => project && action && args && timeout && expires,
            JobAction::Result | JobAction::Cancel => job,
        };
        (host && valid).then(|| {
            (
                effective_host(self.host.get(), default_host).to_owned(),
                self.request(selected),
            )
        })
    }

    fn request(&self, operation: JobAction) -> Request {
        let project = self.project.get().trim();
        let action = self.action.get().trim();
        let job = self.job_id.get().trim();
        match operation {
            JobAction::Status => Request::new(
                format!("Coder bridge status: {project}"),
                ["status", project],
            ),
            JobAction::Result => Request::new(format!("Get job result: {job}"), ["result", job]),
            JobAction::Cancel => {
                Request::new(format!("Cancel pending job: {job}"), ["cancel", job])
            }
            JobAction::Run | JobAction::Queue => {
                let queued = matches!(operation, JobAction::Queue);
                let subject = format!("{project}/{action}");
                let mut request = if queued {
                    Request::new(format!("Queue in Coder: {subject}"), ["queue"])
                        .then(Finish::Queue)
                } else {
                    Request::new(format!("Run through Coder: {subject}"), ["run"])
                        .then(Finish::Run { subject })
                };
                request.option("--timeout", self.timeout.get().trim());
                if queued {
                    request.option("--expires-in", self.expires.get().trim());
                }
                // The remote CLI strips one optional separator after the action.
                // Always supply our own so a user-supplied literal "--" survives.
                request.args.extend(
                    [project, action, "--"]
                        .into_iter()
                        .chain(argument_lines(self.args.get()))
                        .map(str::to_owned),
                );
                request
            }
        }
    }
}

struct Diagnostics {
    wsl: bool,
    distro: Field,
    project_distro: String,
    submitted: bool,
    report: Option<Report>,
}

impl Default for Diagnostics {
    fn default() -> Self {
        Self {
            wsl: cfg!(windows),
            distro: Field::default(),
            project_distro: String::new(),
            submitted: false,
            report: None,
        }
    }
}

impl Diagnostics {
    fn show(&mut self, ui: &mut egui::Ui, ready: bool) -> (Option<Target>, bool) {
        ui.weak("Doctor checks which Localtest dependencies are installed. It does not test Coder connectivity or app readiness.");
        if let Some(report) = &self.report {
            report.show(ui, "doctor-output");
        }
        let mut result = (None, false);
        style::surface(ui, |ui| result = self.controls(ui, ready));
        result
    }

    fn controls(&mut self, ui: &mut egui::Ui, ready: bool) -> (Option<Target>, bool) {
        ui.label("Local runtime");
        ui.horizontal_wrapped(|ui| {
            if ui
                .add_enabled(
                    ready && cfg!(target_os = "linux"),
                    egui::RadioButton::new(!self.wsl, "Native Linux"),
                )
                .clicked()
            {
                self.wsl = false;
            }
            if ui
                .add_enabled(
                    ready && cfg!(windows),
                    egui::RadioButton::new(self.wsl, "Ubuntu in WSL"),
                )
                .clicked()
            {
                self.wsl = true;
            }
        });
        let mut applied = false;
        let mut valid = self.wsl || cfg!(target_os = "linux");
        if self.wsl {
            valid = self
                .distro
                .line(ui, "WSL distribution", self.submitted, |s| {
                    invalid(
                        !s.trim_start().starts_with('-') && !s.chars().any(char::is_control),
                        "Enter the distribution name as listed by WSL.",
                    )
                });
            ui.weak("Leave blank to use the Windows default. Use a distribution with Linux Localtest and systemd installed.");
            if button(
                ui,
                ready && self.project_distro != self.distro.get().trim(),
                "Use this distribution for Projects",
            ) {
                self.submitted = true;
                ui.ctx().request_repaint();
                if valid {
                    self.project_distro = self.distro.get().trim().to_owned();
                    applied = true;
                }
            }
        } else {
            ui.weak("On Windows, run Localtest inside Ubuntu in WSL rather than natively.");
        }
        let mut doctor = None;
        if primary(ui, ready, "Run doctor") {
            self.submitted = true;
            ui.ctx().request_repaint();
            if valid {
                doctor = Some(if self.wsl {
                    Target::Wsl(self.distro.get().trim().to_owned())
                } else {
                    Target::Local
                });
            }
        }
        (doctor, applied)
    }
}

#[derive(Default)]
struct Field {
    value: String,
    visited: bool,
}

impl Field {
    fn new(value: &str) -> Self {
        Self {
            value: value.to_owned(),
            visited: false,
        }
    }
    fn get(&self) -> &str {
        &self.value
    }

    fn line(
        &mut self,
        ui: &mut egui::Ui,
        label: &str,
        submitted: bool,
        validate: impl FnOnce(&str) -> Option<&'static str>,
    ) -> bool {
        self.edit(ui, label, 1, submitted, validate)
    }

    fn area(&mut self, ui: &mut egui::Ui, label: &str, submitted: bool) -> bool {
        self.edit(ui, label, 3, submitted, text_error)
    }

    fn edit(
        &mut self,
        ui: &mut egui::Ui,
        label: &str,
        rows: usize,
        submitted: bool,
        validate: impl FnOnce(&str) -> Option<&'static str>,
    ) -> bool {
        let label = ui.label(label);
        let widget = if rows == 1 {
            egui::TextEdit::singleline(&mut self.value)
        } else {
            egui::TextEdit::multiline(&mut self.value).desired_rows(rows)
        };
        let response = ui
            .add(widget.desired_width(f32::INFINITY))
            .labelled_by(label.id);
        self.visited |= response.lost_focus();
        let failure = validate(&self.value);
        if let Some(message) = failure
            && (submitted || self.visited)
        {
            error(ui, message);
        }
        failure.is_none()
    }
}

fn button(ui: &mut egui::Ui, ready: bool, label: &str) -> bool {
    ui.add_enabled(ready, egui::Button::new(label)).clicked()
}

fn primary(ui: &mut egui::Ui, ready: bool, label: &str) -> bool {
    ui.add_enabled(ready, style::primary(ui, label, ready))
        .clicked()
}

fn error(ui: &mut egui::Ui, message: &str) {
    ui.colored_label(ui.visuals().error_fg_color, message);
}

fn invalid(valid: bool, message: &'static str) -> Option<&'static str> {
    (!valid).then_some(message)
}

fn name_error(value: &str) -> Option<&'static str> {
    invalid(
        project_name(value.trim()),
        "Use 1–40 lowercase letters, digits or hyphens, beginning with a letter.",
    )
}

fn optional_alias_error(value: &str) -> Option<&'static str> {
    invalid(
        value.trim().is_empty() || ssh_alias(value.trim()),
        "Enter an SSH alias without spaces or a leading dash.",
    )
}

fn absolute_error(value: &str) -> Option<&'static str> {
    invalid(
        path_absolute(value),
        "Enter an absolute Linux path starting with /, without control characters.",
    )
}

fn mirror_error(value: &str) -> Option<&'static str> {
    invalid(
        value.is_empty()
            || path_absolute(value)
            || value.strip_prefix('~').is_some_and(path_absolute),
        "Use an absolute Linux path or a path starting with ~/.",
    )
}

fn http_preview(value: &str) -> bool {
    value.parse::<ureq::http::Uri>().is_ok_and(|uri| {
        matches!(uri.scheme_str(), Some("http" | "https"))
            && uri.host().is_some_and(|host| !host.is_empty())
    })
}

fn url_error(value: &str) -> Option<&'static str> {
    let value = value.trim();
    invalid(
        value.is_empty() || http_preview(value),
        "Enter an HTTP or HTTPS URL with a host and no spaces.",
    )
}

fn in_bounds(value: &str, min: u32, max: u32) -> bool {
    value
        .trim()
        .parse::<u32>()
        .is_ok_and(|value| (min..=max).contains(&value))
}

fn port_error(value: &str) -> Option<&'static str> {
    invalid(
        value.trim().is_empty() || in_bounds(value, 1024, 65535),
        "Enter a port between 1024 and 65535, or leave blank.",
    )
}

fn timeout_error(value: &str) -> Option<&'static str> {
    invalid(
        in_bounds(value, 1, 1800),
        "Enter a timeout between 1 and 1800 seconds.",
    )
}

fn expiry_error(value: &str) -> Option<&'static str> {
    invalid(
        in_bounds(value, 1, 86400),
        "Enter a queue expiry between 1 and 86400 seconds.",
    )
}

fn text_error(value: &str) -> Option<&'static str> {
    invalid(
        !value.contains('\0'),
        "Remove NUL characters from this field.",
    )
}

fn argument_lines(text: &str) -> impl Iterator<Item = &str> {
    text.lines().filter(|line| !line.is_empty())
}

fn effective_host<'a>(input: &'a str, default_host: &'a str) -> &'a str {
    if input.trim().is_empty() {
        default_host.trim()
    } else {
        input.trim()
    }
}

fn valid_job_id(id: &str) -> bool {
    id.len() == 32
        && id
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

fn queued_job_id(output: &str) -> Option<String> {
    output.lines().find_map(|line| {
        let entry: serde_json::Value = serde_json::from_str(line).ok()?;
        let id = entry.get("job_id")?.as_str()?;
        (entry.get("status")?.as_str()? == "pending" && valid_job_id(id)).then(|| id.to_owned())
    })
}

fn running_job_id<'a>(output: &'a str, subject: &str) -> Option<&'a str> {
    // The broker writes this line before any result output. Prefer its first occurrence.
    output.lines().find_map(|line| {
        let (id, received_subject) = line.strip_prefix("Ubuntu job ")?.split_once(": ")?;
        (received_subject == subject && valid_job_id(id)).then_some(id)
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_service_state_and_paths_from_the_real_status_format() {
        let rows = parse_projects(&format!("wsl: startup notice\ndemo: activating | http://localhost:3001 | /home/user/source | app\nother: inactive | file:///etc | /home/user/other\n{STATUS_FOOTER}\n")).unwrap();
        assert_eq!(
            (
                &*rows[0].name,
                &*rows[0].state,
                &*rows[0].url,
                &*rows[0].mirror
            ),
            (
                "demo",
                "activating",
                "http://localhost:3001",
                "/home/user/source | app"
            )
        );
        assert!(rows[0].is_preview && !rows[1].is_preview);
        assert!(parse_projects(STATUS_FOOTER).unwrap().is_empty());
        assert!(parse_projects("systemd diagnostic only").is_none());
    }

    #[test]
    fn registration_passes_scripts_and_ignore_patterns_as_literal_option_values() {
        let register = Register {
            name: Field::new("sample"),
            workspace: Field::new("dev"),
            remote: Field::new("/repo/source tree"),
            start: Field::new("--stop"),
            stop: Field::new("echo '$PORT'\necho ok"),
            ignores: Field::new("*.db\n\n--restart-on-change"),
            restart: true,
            ..Register::default()
        };
        assert_eq!(
            register.request().args,
            [
                "add",
                "sample",
                "--workspace=dev",
                "--remote=/repo/source tree",
                "--start=--stop",
                "--stop=echo '$PORT'\necho ok",
                "--ignore=*.db",
                "--ignore=--restart-on-change",
                "--restart-on-change"
            ]
        );
    }

    #[test]
    fn queue_preserves_positional_arguments_including_literal_separator() {
        let jobs = Jobs {
            project: Field::new("sample"),
            action: Field::new("test"),
            args: Field::new("--\r\n\r\n  a b  \r\n$(literal)\r\n   \r\n--flag"),
            ..Jobs::default()
        };
        assert_eq!(
            jobs.request(JobAction::Queue).args,
            [
                "queue",
                "--timeout=600",
                "--expires-in=3600",
                "sample",
                "test",
                "--",
                "--",
                "  a b  ",
                "$(literal)",
                "   ",
                "--flag"
            ]
        );
    }

    #[test]
    fn validates_broker_limits_without_clamping_submitted_values() {
        assert!(timeout_error("1").is_none());
        assert!(timeout_error("1800").is_none());
        assert!(timeout_error("1801").is_some());
        assert!(expiry_error("86400").is_none());
        assert!(expiry_error("86401").is_some());
        assert!(expiry_error("0").is_some());
        assert!(absolute_error("remote.py").is_some());
        assert!(absolute_error("/home/coder/path with spaces/remote.py").is_none());
    }

    #[test]
    fn extracts_the_brokers_job_id_without_using_a_later_action_output_match() {
        let id = "a1234567890123456789012345678901";
        let other_id = "b1234567890123456789012345678901";
        assert_eq!(
            running_job_id(
                &format!(
                    "Ubuntu job not-an-id: app/test\nUbuntu job {id}: app/test\nUbuntu job {other_id}: app/test"
                ),
                "app/test"
            ),
            Some(id)
        );
        assert_eq!(
            running_job_id(&format!("Ubuntu job {id}: other/test"), "app/test"),
            None
        );
        assert_eq!(
            queued_job_id(&format!(
                "SSH notice\n{{\"job_id\":\"{id}\",\"status\":\"pending\"}}\n"
            ))
            .as_deref(),
            Some(id)
        );
        assert!(!valid_job_id(&format!("{id}0")));
    }
}
