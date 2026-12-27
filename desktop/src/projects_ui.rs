use crate::{
    localtest::{Outcome, Runner, Target, path_absolute, path_relative, project_name},
    ssh::{self, DESTINATION_HELP, Destination, MIRROR_HELP, Picker},
    style, wsl,
};
use eframe::egui::{self, RichText};
use shadcn_egui::components::{
    select::Select,
    tabs::{Tabs, TabsVariant},
    textarea::Textarea,
};
use std::time::Duration;

const STATUS_FOOTER: &str =
    "Service active means the companion is running; app readiness appears in localtest logs NAME.";
const ARGUMENT_HELP: &str =
    "One argument per line. Empty lines are skipped; spaces, quotes, and flags are literal.";

const RUNTIME_STORAGE_KEY: &str = "projects-runtime";
const FIELD_MAX_WIDTH: f32 = 560.0;

pub struct Console {
    runner: Runner,
    active: Option<Active>,
    reveal: Option<Page>,
    open_settings: bool,
    runtime: Runtime,
    projects: Projects,
    jobs: Jobs,
    diagnostics: Diagnostics,
}

impl Console {
    pub fn new(storage: Option<&dyn eframe::Storage>) -> Self {
        let runtime = Runtime::load(storage);
        let diagnostics = Diagnostics::new(&runtime);
        Self {
            runner: Runner::default(),
            active: None,
            reveal: None,
            open_settings: false,
            runtime,
            projects: Projects::default(),
            jobs: Jobs::default(),
            diagnostics,
        }
    }

    pub fn save(&self, storage: &mut dyn eframe::Storage) {
        self.runtime.save(storage);
    }

    pub fn take_open_settings(&mut self) -> bool {
        std::mem::take(&mut self.open_settings)
    }

    pub fn projects(&mut self, ui: &mut egui::Ui, coder: &str) {
        if self.runtime.mode == RuntimeMode::Browser {
            ui.label("Choose where to run Localtest. Projects in that runtime will appear here.");
            self.runtime_screen(ui, coder, Page::Projects);
            if let Some(report) = &self.projects.report {
                report.show(ui, "projects-setup");
            }
            return;
        }
        self.poll(ui.ctx());
        self.running(ui, Page::Projects);
        if self.projects.refresh && !self.runner.busy() {
            self.load_projects(ui.ctx());
        }
        let ready = !self.runner.busy();
        if let ProjectList::Unavailable {
            report,
            show_output,
        } = &mut self.projects.list
        {
            let mut retry = false;
            style::surface(ui, |ui| {
                ui.heading("Localtest not found");
                ui.horizontal_wrapped(|ui| self.runtime.show_label(ui, "Runtime:"));
                ui.label("Use Set up Projects & Jobs in Settings to install Localtest in this runtime, or choose another runtime.");
                ui.horizontal_wrapped(|ui| {
                    self.open_settings |= primary(ui, true, "Configure runtime");
                    retry = ui
                        .add_enabled(ready, style::secondary("Retry project load"))
                        .clicked();
                    let label = if *show_output {
                        "Hide command output"
                    } else {
                        "Show command output"
                    };
                    if ui.add(style::quiet(label)).clicked() {
                        *show_output = !*show_output;
                    }
                });
            });
            if *show_output {
                report.show(ui, "runtime-unavailable");
            }
            if retry {
                self.load_projects(ui.ctx());
            }
            return;
        }
        ui.horizontal_wrapped(|ui| {
            self.runtime.show_label(ui, "Runtime:");
            self.open_settings |= ui.add(style::quiet("Configure runtime")).clicked();
        });
        if matches!(self.projects.list, ProjectList::Failed(_)) {
            ui.label("Check that Localtest is available in this runtime. Use Settings to run doctor or change runtimes.");
        }
        match self.projects.show(ui, ready, self.runtime.mode) {
            Some(ProjectCommand::Refresh) => self.load_projects(ui.ctx()),
            Some(ProjectCommand::Run(request)) => {
                if let Some(target) = self.runtime.target() {
                    self.start(ui.ctx(), Page::Projects, target, request);
                }
            }
            None => {}
        }
    }

    pub fn jobs(&mut self, ui: &mut egui::Ui, default_host: &str) {
        self.poll(ui.ctx());
        self.running(ui, Page::Jobs);
        if let Some((host, request)) = self.jobs.show(ui, default_host, !self.runner.busy()) {
            self.start(ui.ctx(), Page::Jobs, Target::Coder(host), request);
        }
    }

    pub fn diagnostics(&mut self, ui: &mut egui::Ui, coder: &str) {
        self.runtime_screen(ui, coder, Page::Diagnostics);
    }

    fn runtime_screen(&mut self, ui: &mut egui::Ui, coder: &str, page: Page) {
        self.poll(ui.ctx());
        self.running(ui, page);
        let (applied, doctor, setup) =
            self.diagnostics
                .show(ui, !self.runner.busy(), &self.runtime, coder);
        if let Some(runtime) = setup
            && let Some(target) = runtime.target()
        {
            let active = Active {
                page,
                title: "Set up Projects & Jobs".into(),
                destination: coder.to_owned(),
                finish: Finish::Setup(runtime),
            };
            self.reveal = Some(page);
            match self.runner.setup(ui.ctx(), target, coder.to_owned()) {
                Ok(()) => self.active = Some(active),
                Err(output) => self.complete(
                    active,
                    Outcome {
                        success: false,
                        output,
                    },
                ),
            }
            ui.ctx().request_repaint();
        }
        if let Some(runtime) = applied {
            self.runtime = runtime;
            self.projects = Projects::default();
        }
        if let Some(target) = doctor {
            self.start(ui.ctx(), page, target, Request::new("Doctor", ["doctor"]));
        }
    }

    fn load_projects(&mut self, ctx: &egui::Context) {
        if let Some(target) = self.runtime.target() {
            self.projects.refresh = false;
            self.projects.list = ProjectList::Loading;
            self.start(
                ctx,
                Page::Projects,
                target,
                Request::new("Refresh projects", ["status"]).then(Finish::List),
            );
        }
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
            Target::RemoteLinux(host) => format!("Remote Linux: {host}"),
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
                self.projects.tab = ProjectsTab::Registered;
                self.projects.select = name;
                self.projects.actions = ProjectActions::default();
                self.projects.refresh = true;
            }
            Finish::Lifecycle => self.projects.refresh = true,
            Finish::Setup(runtime) if report.outcome.success => {
                self.runtime = runtime;
                self.projects = Projects::default();
            }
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
            ui.horizontal_wrapped(|ui| {
                ui.spinner();
                ui.label(format!(
                    "Running: {} · {}",
                    active.title, active.destination
                ));
            });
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
    Setup(Runtime),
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
    fn jump_button(&self, ui: &mut egui::Ui) -> bool {
        let label = if self.outcome.success {
            "View latest output"
        } else {
            "View command error"
        };
        ui.add(style::quiet(label)).clicked()
    }

    fn show(&self, ui: &mut egui::Ui, salt: &str) {
        style::section(ui, |ui| {
            let label = ui.heading("Command output");
            ui.horizontal_wrapped(|ui| {
                ui.label(RichText::new(&self.title).strong());
                ui.weak(&self.destination);
                if !self.outcome.output.is_empty() && ui.add(style::quiet("Copy output")).clicked()
                {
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
                return;
            }

            let p = style::Palette::from_ui(ui);
            egui::Frame::new()
                .fill(p.subtle)
                .corner_radius(4)
                .inner_margin(egui::Margin::same(8))
                .show(ui, |ui| {
                    egui::ScrollArea::vertical()
                        .id_salt(salt)
                        .auto_shrink([false, true])
                        .max_height(200.0)
                        .show(ui, |ui| {
                            let mut text = self.outcome.output.as_str();
                            ui.add(
                                egui::TextEdit::multiline(&mut text)
                                    .frame(egui::Frame::NONE)
                                    .font(egui::TextStyle::Monospace)
                                    .desired_rows(1)
                                    .desired_width(ui.available_width().max(0.0)),
                            )
                            .labelled_by(label.id);
                        });
                });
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
    Unavailable { report: Report, show_output: bool },
    Failed(Report),
}

enum ProjectCommand {
    Refresh,
    Run(Request),
}

#[derive(Clone, Copy, Default, PartialEq, Eq)]
enum ProjectsTab {
    #[default]
    Registered,
    New,
}

struct Projects {
    tab: ProjectsTab,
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
            tab: ProjectsTab::default(),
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
        self.list = if report.outcome.output.lines().any(|line| {
            matches!(
                line,
                "Install the Linux companion with companion/install.sh."
                    | "localtest was not found on PATH or in ~/.local/bin."
            )
        }) {
            ProjectList::Unavailable {
                report,
                show_output: false,
            }
        } else {
            ProjectList::Failed(report)
        };
    }

    fn show(
        &mut self,
        ui: &mut egui::Ui,
        ready: bool,
        mode: RuntimeMode,
    ) -> Option<ProjectCommand> {
        let mut command = None;
        let mut view_output = false;
        ui.horizontal_wrapped(|ui| {
            tabs(
                ui,
                &mut self.tab,
                [
                    (ProjectsTab::Registered, "Registered projects"),
                    (ProjectsTab::New, "New project"),
                ],
            );
            if self.tab == ProjectsTab::Registered
                && ui
                    .add_enabled(ready, style::quiet("Refresh projects"))
                    .clicked()
            {
                command = Some(ProjectCommand::Refresh);
            }
            view_output = self
                .report
                .as_ref()
                .is_some_and(|report| report.jump_button(ui));
        });
        match self.tab {
            ProjectsTab::Registered => {
                match &self.list {
                    ProjectList::Unloaded | ProjectList::Loading => {
                        ui.weak("Reading projects and service states…");
                    }
                    ProjectList::Unavailable { .. } => {}
                    ProjectList::Failed(report) => report.show(ui, "project-list-error"),
                    ProjectList::Ready(rows) if rows.is_empty() => {
                        ui.label("No projects registered in this runtime. Use New project to register one.");
                    }
                    ProjectList::Ready(rows) => {
                        select_project(ui, rows, &mut self.select, &mut self.actions);
                        if let Some(row) = rows.iter().find(|row| row.name == self.select) {
                            style::section(ui, |ui| {
                                project_summary(ui, row, mode == RuntimeMode::Remote)
                            });
                            if let Some(request) = self.actions.show(ui, &row.name, ready) {
                                command = Some(ProjectCommand::Run(request));
                            }
                        }
                    }
                }
            }
            ProjectsTab::New => {
                command = self
                    .register
                    .show(ui, ready, mode == RuntimeMode::Native)
                    .map(ProjectCommand::Run);
            }
        }

        if let Some(report) = &self.report {
            if view_output {
                ui.scroll_to_cursor(Some(egui::Align::Min));
            }
            report.show(ui, "project-output");
        }
        command
    }
}

fn select_project(
    ui: &mut egui::Ui,
    rows: &[ProjectRow],
    selected: &mut String,
    actions: &mut ProjectActions,
) {
    let label = ui.label("Selected project");
    let selection = egui::ComboBox::from_id_salt("project-select")
        .width(ui.available_width().clamp(0.0, 360.0))
        .selected_text(selected.as_str())
        .show_ui(ui, |ui| {
            for row in rows {
                if ui
                    .selectable_label(row.name == *selected, row.name.as_str())
                    .clicked()
                {
                    return Some(&row.name);
                }
            }
            None
        });
    selection.response.labelled_by(label.id);
    if let Some(Some(name)) = selection.inner
        && name.as_str() != selected.as_str()
    {
        selected.clone_from(name);
        *actions = ProjectActions::default();
    }
}

fn project_summary(ui: &mut egui::Ui, row: &ProjectRow, remote: bool) {
    ui.horizontal_wrapped(|ui| {
        ui.label("Service:");
        ui.label(RichText::new(&row.state).strong());
        ui.weak("Service state does not indicate app readiness.");
    });
    ui.horizontal_wrapped(|ui| {
        ui.label("Preview URL:");
        ui.monospace(&row.url);
        if row.is_preview {
            ui.hyperlink_to("Open preview", &row.url);
        }
    });
    if remote && row.is_preview {
        ui.weak("A loopback preview on the remote host needs a port forward to open here.");
    }
    ui.horizontal_wrapped(|ui| {
        ui.label("Mirror directory:");
        ui.monospace(&row.mirror);
    });
}

#[derive(Clone, Copy, Default, PartialEq, Eq)]
enum RegisterTab {
    #[default]
    Basics,
    Runtime,
}

#[derive(Default)]
struct Register {
    tab: RegisterTab,
    name: Field,
    workspace: Field,
    remote: Field,
    host: Field,
    saved_hosts: Picker,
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
    fn show(&mut self, ui: &mut egui::Ui, ready: bool, native: bool) -> Option<Request> {
        let heading = ui.heading("Register a source mirror");
        ui.weak(
            "Coder is authoritative for the one-way mirror. Registration does not start the app.",
        );
        tabs(
            ui,
            &mut self.tab,
            [
                (RegisterTab::Basics, "Basics"),
                (RegisterTab::Runtime, "Runtime"),
            ],
        );
        ui.push_id(self.tab as u8, |ui| match self.tab {
            RegisterTab::Basics => style::section(ui, |ui| self.basics(ui, native)),
            RegisterTab::Runtime if ui.available_width() >= 640.0 => {
                ui.columns(2, |columns| {
                    style::section(&mut columns[0], |ui| self.mirror_settings(ui));
                    style::section(&mut columns[1], |ui| self.app_settings(ui));
                });
            }
            RegisterTab::Runtime => {
                style::section(ui, |ui| self.mirror_settings(ui));
                style::section(ui, |ui| self.app_settings(ui));
            }
        });
        if !primary(ui, ready, "Register project") {
            return None;
        }
        let request = self.submit();
        if request.is_none() {
            heading.scroll_to_me(Some(egui::Align::Min));
            ui.ctx().request_repaint();
        }
        request
    }

    fn submit(&mut self) -> Option<Request> {
        self.submitted = true;
        if let Some(tab) = self.first_invalid_tab() {
            self.tab = tab;
            return None;
        }
        Some(self.request())
    }

    fn basics(&mut self, ui: &mut egui::Ui, native: bool) {
        ui.heading("Project and Coder checkout");
        let submitted = self.submitted;
        self.name
            .line(ui, "Project name (required)", submitted, name_error);
        self.workspace
            .line(ui, "Coder workspace (required)", submitted, workspace_error);
        self.remote.line(
            ui,
            "Coder source directory (required)",
            submitted,
            absolute_error,
        );
        ui.weak("Use the absolute Linux path of the source checkout inside Coder.");
        self.host.ssh_line(
            ui,
            "SSH destination override",
            submitted,
            native.then_some(&mut self.saved_hosts),
            mirror_destination_error,
        );
        ui.weak("When blank, uses WORKSPACE.coder in the selected runtime’s SSH configuration.");
    }

    fn mirror_settings(&mut self, ui: &mut egui::Ui) {
        ui.heading("Mirror and preview");
        let submitted = self.submitted;
        self.mirror
            .line(ui, "Mirror directory", submitted, mirror_error);
        ui.weak("Choose a new or empty Linux directory. Defaults to ~/localtest/NAME.");
        self.url.line(ui, "Preview URL", submitted, url_error);
        self.port.line(ui, "Preview port", submitted, port_error);
        ui.weak("Leave blank to choose an unused profile port starting at 3000.");
        self.ignores
            .area(ui, "Additional ignore patterns", submitted);
        ui.weak("One pattern per line. Add any local secret or data paths not already ignored.");
    }

    fn app_settings(&mut self, ui: &mut egui::Ui) {
        ui.heading("App scripts");
        let submitted = self.submitted;
        self.setup.area(ui, "Setup script", submitted);
        self.start.area(ui, "Foreground start script", submitted);
        self.stop.area(ui, "Stop / cleanup script", submitted);
        ui.weak("Scripts run as trusted Bash code in the mirror. Leave start blank for Node autodetection.");
        ui.checkbox(
            &mut self.restart,
            "Restart on source changes (for apps without hot reload)",
        );
    }

    fn first_invalid_tab(&self) -> Option<RegisterTab> {
        if name_error(self.name.get()).is_some()
            || workspace_error(self.workspace.get()).is_some()
            || absolute_error(self.remote.get()).is_some()
            || mirror_destination_error(self.host.get()).is_some()
        {
            return Some(RegisterTab::Basics);
        }
        (mirror_error(self.mirror.get()).is_some()
            || url_error(self.url.get()).is_some()
            || port_error(self.port.get()).is_some()
            || [&self.ignores, &self.setup, &self.start, &self.stop]
                .iter()
                .any(|field| text_error(field.get()).is_some()))
        .then_some(RegisterTab::Runtime)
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

#[derive(Clone, Copy, Default, PartialEq, Eq)]
enum ProjectTab {
    #[default]
    App,
    Bridge,
    Actions,
}

#[derive(Clone, Copy, Default, PartialEq, Eq)]
enum ActionTab {
    #[default]
    Run,
    Register,
}

#[derive(Default)]
struct ProjectActions {
    tab: ProjectTab,
    action_tab: ActionTab,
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
        tabs(
            ui,
            &mut self.tab,
            [
                (ProjectTab::App, "App"),
                (ProjectTab::Bridge, "Bridge"),
                (ProjectTab::Actions, "Actions"),
            ],
        );
        ui.push_id(self.tab as u8, |ui| match self.tab {
            ProjectTab::App => Self::app(ui, project, ready),
            ProjectTab::Bridge => self.bridge(ui, project, ready),
            ProjectTab::Actions => self.named_actions(ui, project, ready),
        })
        .inner
    }

    fn app(ui: &mut egui::Ui, project: &str, ready: bool) -> Option<Request> {
        let mut request = None;
        style::section(ui, |ui| {
            ui.heading("App service");
            ui.weak("Start enables the service at login. Stop disables it and pauses sync without removing the mirror or its data.");
            ui.horizontal_wrapped(|ui| {
                if primary(ui, ready, "Start / restart app") {
                    request = Some(
                        Request::new(format!("Start app: {project}"), ["start", project])
                            .then(Finish::Lifecycle),
                    );
                }
                if ui
                    .add_enabled(ready, style::destructive("Stop app"))
                    .clicked()
                {
                    request = Some(
                        Request::new(format!("Stop app: {project}"), ["stop", project])
                            .then(Finish::Lifecycle),
                    );
                }
            });
        });
        style::section(ui, |ui| {
            ui.heading("Inspect app");
            ui.horizontal_wrapped(|ui| {
                if ui
                    .add_enabled(ready, style::secondary("Service health"))
                    .clicked()
                {
                    request = Some(Request::new(
                        format!("Service health: {project}"),
                        ["runtime", "health", project],
                    ));
                }
                if ui
                    .add_enabled(ready, style::secondary("Recent logs"))
                    .clicked()
                {
                    request = Some(Request::new(
                        format!("Recent logs: {project}"),
                        ["run", project, "journal", "80"],
                    ));
                }
                let more = ui.add_enabled(ready, style::quiet("Other checks").has_popup(true));
                if ready {
                    egui::Popup::menu(&more).show(|ui| {
                        for (label, args) in [
                            ("App status", &["run", project, "status"][..]),
                            ("Sync status", &["sync-status", project][..]),
                            ("Runtime plan", &["runtime", "plan", project][..]),
                            ("Config path", &["config", project][..]),
                        ] {
                            if ui.add(style::quiet(label)).clicked() {
                                request = Some(Request::new(
                                    format!("{label}: {project}"),
                                    args.iter().copied(),
                                ));
                                ui.close();
                            }
                        }
                    });
                }
            });
        });
        request
    }

    fn bridge(&mut self, ui: &mut egui::Ui, project: &str, ready: bool) -> Option<Request> {
        let mut request = None;
        style::section(ui, |ui| {
            ui.heading("Command bridge");
            ui.weak("The outbound bridge receives action requests from Coder independently of the app service. Disabling it stops requests without stopping the app.");
            ui.horizontal_wrapped(|ui| {
                if ui
                    .add_enabled(ready, style::secondary("Bridge status"))
                    .clicked()
                {
                    request = Some(Request::new(
                        format!("Bridge status: {project}"),
                        ["bridge", "status", project],
                    ));
                }
                if ui
                    .add_enabled(ready, style::destructive("Disable bridge"))
                    .clicked()
                {
                    request = Some(Request::new(
                        format!("Disable bridge: {project}"),
                        ["bridge", "disable", project],
                    ));
                }
            });
        });
        style::section(ui, |ui| {
            ui.heading("Broker configuration");
            let valid = self
                .broker
                .line(ui, "Broker path in Coder", self.enable_attempted, |s| {
                    if s.is_empty() {
                        None
                    } else {
                        absolute_error(s)
                    }
                });
            ui.weak("Leave blank to use the installed Coder broker or a previously saved path. Only enter a path to override it.");
            if primary(ui, ready, "Enable / reload bridge") {
                self.enable_attempted = true;
                ui.ctx().request_repaint();
                if valid {
                    let mut enable = Request::new(
                        format!("Enable bridge: {project}"),
                        ["bridge", "enable", project],
                    );
                    enable.option("--broker", self.broker.get());
                    request = Some(enable);
                }
            }
        });
        request
    }

    fn named_actions(&mut self, ui: &mut egui::Ui, project: &str, ready: bool) -> Option<Request> {
        tabs(
            ui,
            &mut self.action_tab,
            [(ActionTab::Run, "Run"), (ActionTab::Register, "Register")],
        );
        let mut request = None;
        style::section(ui, |ui| {
            request = ui
                .push_id(self.action_tab as u8, |ui| match self.action_tab {
                    ActionTab::Run => self.run_action(ui, project, ready),
                    ActionTab::Register => self.register_action(ui, project, ready),
                })
                .inner;
        });
        request
    }

    fn run_action(&mut self, ui: &mut egui::Ui, project: &str, ready: bool) -> Option<Request> {
        ui.heading("Run a named action");
        ui.weak("Run a saved action in the project runtime.");
        let form = &mut self.run;
        let name = form
            .name
            .line(ui, "Action to run", form.submitted, name_error);
        let args = form.text.area(ui, "Action arguments", form.submitted);
        ui.weak(ARGUMENT_HELP);
        if !primary(ui, ready, "Run action") {
            return None;
        }
        form.submitted = true;
        ui.ctx().request_repaint();
        (name && args).then(|| {
            let action = form.name.get().trim();
            Request::new(
                format!("Run action: {project}/{action}"),
                ["run", project, action]
                    .into_iter()
                    .chain(argument_lines(form.text.get())),
            )
        })
    }

    fn register_action(
        &mut self,
        ui: &mut egui::Ui,
        project: &str,
        ready: bool,
    ) -> Option<Request> {
        ui.heading("Register a named action");
        let form = &mut self.register;
        let name = form.name.line(ui, "Action name", form.submitted, |s| {
            name_error(s).or_else(|| {
                invalid(
                    !matches!(s.trim(), "status" | "journal"),
                    "Built-in action names are reserved.",
                )
            })
        });
        let cwd = self.cwd.line(ui, "Working directory", form.submitted, |s| {
            invalid(
                s.is_empty() || path_relative(s),
                "Use a path relative to the mirror without parent components (..).",
            )
        });
        ui.weak("Leave the working directory blank to use the project root.");
        let command = form
            .text
            .edit(ui, "Bash command (required)", true, form.submitted, |s| {
                text_error(s).or_else(|| {
                    invalid(
                        !s.trim().is_empty(),
                        "Enter the trusted command to register.",
                    )
                })
            });
        ui.weak("Saving replaces any action with this name. Preserve positional arguments with \"$@\"; never evaluate arguments as code.");
        ui.weak("Reload the bridge after saving to advertise the action in Coder.");
        if !primary(ui, ready, "Save named action") {
            return None;
        }
        form.submitted = true;
        ui.ctx().request_repaint();
        (name && cwd && command).then(|| {
            let action = form.name.get().trim();
            let mut save = Request::new(
                format!("Save action: {project}/{action}"),
                ["action", project, action],
            );
            save.option("--command", form.text.get());
            save.option("--cwd", self.cwd.get());
            save
        })
    }
}

#[derive(Clone, Copy, Default, PartialEq, Eq)]
enum JobsTab {
    #[default]
    Overview,
    Run,
    Queue,
    History,
}

#[derive(Clone, Copy)]
enum JobAction {
    Status,
    Capabilities,
    Recent,
    Progress,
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
    tab: JobsTab,
    host: Field,
    saved_hosts: Picker,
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
            tab: JobsTab::default(),
            host: Field::default(),
            saved_hosts: Picker::default(),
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
        tabs(
            ui,
            &mut self.tab,
            [
                (JobsTab::Overview, "Overview"),
                (JobsTab::Run, "Run"),
                (JobsTab::Queue, "Queue"),
                (JobsTab::History, "History"),
            ],
        );
        let mut command = None;
        if ui.available_width() >= 720.0 {
            ui.columns(2, |columns| {
                style::section(&mut columns[0], |ui| {
                    command = self.form(ui, default_host, ready);
                });
                self.show_report(&mut columns[1]);
            });
        } else {
            let view_output = self
                .report
                .as_ref()
                .is_some_and(|report| report.jump_button(ui));
            style::section(ui, |ui| {
                command = self.form(ui, default_host, ready);
            });
            if view_output {
                ui.scroll_to_cursor(Some(egui::Align::Min));
            }
            self.show_report(ui);
        }
        command
    }

    fn show_report(&self, ui: &mut egui::Ui) {
        if let Some(report) = &self.report {
            report.show(ui, "coder-output");
        } else {
            style::section(ui, |ui| {
                ui.heading("Command output");
                ui.weak("Results appear here when a command finishes.");
            });
        }
    }

    fn form(
        &mut self,
        ui: &mut egui::Ui,
        default_host: &str,
        ready: bool,
    ) -> Option<(String, Request)> {
        let tab = self.tab;
        ui.heading(match tab {
            JobsTab::Overview => "Bridge overview",
            JobsTab::Run => "Run an action now",
            JobsTab::Queue => "Queue an action for later",
            JobsTab::History => "Look up a job",
        });
        let host = self.host.ssh_line(
            ui,
            "Coder SSH destination",
            self.tried.is_some(),
            Some(&mut self.saved_hosts),
            |s| {
                invalid(
                    Destination::parse(effective_host(s, default_host)).is_some(),
                    DESTINATION_HELP,
                )
            },
        );
        if !default_host.trim().is_empty() && self.host.get().trim().is_empty() {
            ui.horizontal_wrapped(|ui| {
                ui.weak("Default from Connect:");
                ui.monospace(default_host.trim());
            });
        }

        let (selected, valid) = ui
            .push_id(tab as u8, |ui| match tab {
                JobsTab::Overview => self.overview(ui, ready),
                JobsTab::Run | JobsTab::Queue => self.send_action(ui, ready, tab == JobsTab::Queue),
                JobsTab::History => self.history(ui, ready),
            })
            .inner?;
        self.tried = Some(selected);
        ui.ctx().request_repaint();
        (host && valid).then(|| {
            (
                effective_host(self.host.get(), default_host).to_owned(),
                self.request(selected),
            )
        })
    }

    fn overview(&mut self, ui: &mut egui::Ui, ready: bool) -> Option<(JobAction, bool)> {
        let project = self.project.line(
            ui,
            "Project name",
            matches!(
                self.tried,
                Some(JobAction::Status | JobAction::Capabilities | JobAction::Recent)
            ),
            name_error,
        );
        ui.weak("Check which actions the Ubuntu bridge advertises. Run requires an online bridge; Queue can run after reconnection.");
        let mut selected = None;
        ui.horizontal_wrapped(|ui| {
            if primary(ui, ready, "Check bridge status") {
                selected = Some(JobAction::Status);
            }
            for (label, action) in [
                ("Capabilities", JobAction::Capabilities),
                ("Recent jobs", JobAction::Recent),
            ] {
                if ui.add_enabled(ready, style::secondary(label)).clicked() {
                    selected = Some(action);
                }
            }
        });
        selected.map(|action| (action, project))
    }

    fn send_action(
        &mut self,
        ui: &mut egui::Ui,
        ready: bool,
        queued: bool,
    ) -> Option<(JobAction, bool)> {
        if queued {
            ui.weak("Queue only if you want the action to execute after the bridge reconnects. Jobs are not replayed automatically.");
        } else {
            ui.weak("The Ubuntu bridge must be online. If a command fails, check its result before trying again.");
        }
        let submitting = matches!(self.tried, Some(JobAction::Run | JobAction::Queue));
        let project = self
            .project
            .line(ui, "Project name", submitting, name_error);
        let action = self.action.line(ui, "Named action", submitting, name_error);
        let args = self.args.area(ui, "Action arguments", submitting);
        ui.weak(ARGUMENT_HELP);
        ui.weak("Arguments and output are recorded in Coder. Do not send secrets.");
        let timeout = self
            .timeout
            .line(ui, "Action timeout (seconds)", submitting, timeout_error);
        if queued {
            let expires = self.expires.line(
                ui,
                "Queue expiry (seconds)",
                matches!(self.tried, Some(JobAction::Queue)),
                expiry_error,
            );
            ui.weak("The request expires if it does not start within 1–86400 seconds.");
            primary(ui, ready, "Queue action").then_some((
                JobAction::Queue,
                project && action && args && timeout && expires,
            ))
        } else {
            primary(ui, ready, "Run now")
                .then_some((JobAction::Run, project && action && args && timeout))
        }
    }

    fn history(&mut self, ui: &mut egui::Ui, ready: bool) -> Option<(JobAction, bool)> {
        if let Some(receipt) = &self.latest {
            ui.weak(format!("Last job captured on {}", receipt.host));
            ui.horizontal_wrapped(|ui| {
                ui.monospace(&receipt.id);
                if ui.add(style::quiet("Copy job ID")).clicked() {
                    ui.ctx().copy_text(receipt.id.clone());
                }
            });
            if ui
                .add_enabled(ready, style::secondary("Use captured job ID and alias"))
                .clicked()
            {
                self.job_id.value.clone_from(&receipt.id);
                self.host.value.clone_from(&receipt.host);
                ui.ctx().request_repaint();
            }
        }
        let job = self.job_id.line(
            ui,
            "Job ID",
            matches!(
                self.tried,
                Some(JobAction::Result | JobAction::Progress | JobAction::Cancel)
            ),
            |s| {
                invalid(
                    valid_job_id(s.trim()),
                    "Enter the 32-character hexadecimal ID reported by the broker.",
                )
            },
        );
        let mut selected = None;
        ui.horizontal_wrapped(|ui| {
            if primary(ui, ready, "Get result") {
                selected = Some(JobAction::Result);
            }
            if ui
                .add_enabled(ready, style::secondary("Job progress"))
                .clicked()
            {
                selected = Some(JobAction::Progress);
            }
            if ui
                .add_enabled(ready, style::destructive("Request cancellation"))
                .clicked()
            {
                selected = Some(JobAction::Cancel);
            }
        });
        ui.weak("Cancellation cannot undo changes. Check the result before retrying an interrupted operation.");
        selected.map(|operation| (operation, job))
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
            JobAction::Capabilities => Request::new(
                format!("Available actions: {project}"),
                ["capabilities", project],
            ),
            JobAction::Recent => {
                Request::new(format!("Recent jobs: {project}"), ["history", project])
            }
            JobAction::Progress => Request::new(format!("Job progress: {job}"), ["logs", job]),
            JobAction::Result => Request::new(format!("Get job result: {job}"), ["result", job]),
            JobAction::Cancel => Request::new(format!("Cancel job: {job}"), ["cancel", job]),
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

#[derive(Clone, Copy, PartialEq, Eq)]
enum RuntimeMode {
    Browser,
    Native,
    Wsl,
    Remote,
}

impl RuntimeMode {
    const ALL: [Self; 4] = [Self::Browser, Self::Native, Self::Wsl, Self::Remote];

    fn key(self) -> &'static str {
        match self {
            Self::Browser => "browser",
            Self::Native => "native",
            Self::Wsl => "wsl",
            Self::Remote => "remote",
        }
    }

    fn label(self) -> &'static str {
        match self {
            Self::Browser => "No project runtime",
            Self::Native => "Native Linux",
            Self::Wsl => "WSL distribution",
            Self::Remote => "Remote Linux via SSH",
        }
    }

    fn available(self) -> bool {
        match self {
            Self::Browser | Self::Remote => true,
            Self::Native => cfg!(target_os = "linux"),
            Self::Wsl => cfg!(windows),
        }
    }

    fn validate(self, endpoint: &str) -> Option<&'static str> {
        match self {
            Self::Wsl => invalid(
                wsl::valid_name(endpoint.trim()),
                "Enter the distribution name as listed by WSL.",
            ),
            Self::Remote => invalid(Destination::parse(endpoint).is_some(), DESTINATION_HELP),
            Self::Browser | Self::Native => None,
        }
    }

    fn target(self, endpoint: &str) -> Option<Target> {
        match self {
            Self::Browser => None,
            Self::Native => Some(Target::Local),
            Self::Wsl => Some(Target::Wsl(endpoint.to_owned())),
            Self::Remote => Some(Target::RemoteLinux(endpoint.to_owned())),
        }
    }

    fn show_label(self, ui: &mut egui::Ui, prefix: &str, endpoint: &str) {
        ui.weak(prefix);
        ui.label(RichText::new(self.label()).strong());
        if !endpoint.is_empty() {
            ui.label(endpoint);
        } else if self == Self::Wsl {
            ui.weak("(Windows default)");
        }
    }
}

struct Runtime {
    mode: RuntimeMode,
    endpoint: String,
}

impl Runtime {
    fn load(storage: Option<&dyn eframe::Storage>) -> Self {
        let Some(saved) = storage.and_then(|storage| storage.get_string(RUNTIME_STORAGE_KEY))
        else {
            return Self {
                mode: if RuntimeMode::Native.available() {
                    RuntimeMode::Native
                } else {
                    RuntimeMode::Browser
                },
                endpoint: String::new(),
            };
        };
        if let Some((key, endpoint)) = saved.split_once(':')
            && let Some(mode) = RuntimeMode::ALL.into_iter().find(|mode| mode.key() == key)
            && mode.available()
            && mode.validate(endpoint).is_none()
        {
            return Self {
                mode,
                endpoint: endpoint.trim().to_owned(),
            };
        }
        Self {
            mode: RuntimeMode::Browser,
            endpoint: String::new(),
        }
    }

    fn save(&self, storage: &mut dyn eframe::Storage) {
        storage.set_string(
            RUNTIME_STORAGE_KEY,
            format!("{}:{}", self.mode.key(), self.endpoint),
        );
    }

    fn target(&self) -> Option<Target> {
        self.mode.target(&self.endpoint)
    }

    fn show_label(&self, ui: &mut egui::Ui, prefix: &str) {
        self.mode.show_label(ui, prefix, &self.endpoint);
    }
}

struct Diagnostics {
    mode: RuntimeMode,
    distro: String,
    installed_wsl: wsl::Installed,
    #[cfg(windows)]
    wsl_setup_script: Option<std::path::PathBuf>,
    #[cfg(windows)]
    wsl_install_message: Option<String>,
    remote: Field,
    saved_hosts: Picker,
    submitted: bool,
    report: Option<Report>,
}

impl Diagnostics {
    fn new(runtime: &Runtime) -> Self {
        let (mut distro, mut remote) = (String::new(), Field::default());
        match runtime.mode {
            RuntimeMode::Wsl => distro.clone_from(&runtime.endpoint),
            RuntimeMode::Remote => remote.value.clone_from(&runtime.endpoint),
            RuntimeMode::Browser | RuntimeMode::Native => {}
        }
        Self {
            mode: if runtime.mode == RuntimeMode::Browser && RuntimeMode::Wsl.available() {
                RuntimeMode::Wsl
            } else {
                runtime.mode
            },
            distro,
            installed_wsl: wsl::Installed::default(),
            #[cfg(windows)]
            wsl_setup_script: wsl::bundled_setup(),
            #[cfg(windows)]
            wsl_install_message: None,
            remote,
            saved_hosts: Picker::default(),
            submitted: false,
            report: None,
        }
    }

    fn show(
        &mut self,
        ui: &mut egui::Ui,
        ready: bool,
        current: &Runtime,
        coder: &str,
    ) -> (Option<Runtime>, Option<Target>, Option<Runtime>) {
        let result = self.controls(ui, ready, current, coder);
        if let Some(report) = &self.report {
            report.show(ui, "doctor-output");
        }
        result
    }

    fn controls(
        &mut self,
        ui: &mut egui::Ui,
        ready: bool,
        current: &Runtime,
        coder: &str,
    ) -> (Option<Runtime>, Option<Target>, Option<Runtime>) {
        let mut applied = false;
        let mut valid = false;
        style::section(ui, |ui| {
            ui.heading("Localtest runtime");
            ui.horizontal_wrapped(|ui| current.show_label(ui, "Currently using:"));
            ui.weak("Choose the Linux runtime where your projects will run. Browser sharing does not need one.");
            if cfg!(windows) {
                ui.weak("To use Windows without WSL, choose Remote Linux via SSH. Your projects run on that Linux machine.");
            }
            self.select_runtime(ui);
            valid = self.runtime_fields(ui);
            let changed = self.mode != current.mode || self.endpoint() != current.endpoint;
            applied = primary(
                ui,
                ready && changed && (self.mode != RuntimeMode::Wsl || valid),
                "Apply runtime",
            );
        });

        let mode = self.mode;
        let mut doctor = false;
        let mut setup = false;
        if mode != RuntimeMode::Browser {
            style::section(ui, |ui| {
                ui.heading("Install project tools");
                ui.horizontal_wrapped(|ui| {
                    mode.show_label(ui, "Linux companion:", self.endpoint())
                });
                ui.horizontal_wrapped(|ui| {
                    ui.weak("Coder broker:");
                    if Destination::parse(coder).is_some() {
                        ui.monospace(coder);
                    } else {
                        ui.label("Enter a valid Coder SSH address on Connect first.");
                    }
                });
                ui.weak("Installs missing tools for your user on these two targets and verifies them. Does not start a project, enable a bridge, or share your browser.");
                setup = primary(
                    ui,
                    ready && valid && Destination::parse(coder).is_some(),
                    "Set up Projects & Jobs",
                );
            });
            style::section(ui, |ui| {
                ui.heading("Check dependencies");
                ui.weak("Doctor checks installed dependencies, not Coder connectivity or app readiness. You can test a runtime before applying it.");
                ui.horizontal_wrapped(|ui| mode.show_label(ui, "Doctor target:", self.endpoint()));
                doctor = ui
                    .add_enabled(
                        ready && (mode != RuntimeMode::Wsl || valid),
                        style::secondary("Run doctor"),
                    )
                    .clicked();
            });
        }
        if applied || doctor {
            self.submitted = true;
            ui.ctx().request_repaint();
        }
        (
            (applied && valid).then(|| Runtime {
                mode,
                endpoint: self.endpoint().to_owned(),
            }),
            if doctor && valid {
                mode.target(self.endpoint())
            } else {
                None
            },
            setup.then(|| Runtime {
                mode,
                endpoint: self.endpoint().to_owned(),
            }),
        )
    }

    fn select_runtime(&mut self, ui: &mut egui::Ui) {
        let mut modes = RuntimeMode::ALL.into_iter().filter(|mode| mode.available());
        let available: [_; RuntimeMode::ALL.len()] = std::array::from_fn(|_| modes.next());
        let labels = available.map(|mode| mode.map_or("", RuntimeMode::label));
        let count = available.iter().flatten().count();
        let mut selected = available
            .iter()
            .position(|&mode| mode == Some(self.mode))
            .unwrap_or(count);
        let label = ui.label("Runtime mode");
        let width = ui.available_width().clamp(0.0, FIELD_MAX_WIDTH);
        let response = ui
            .add(Select::new("runtime-mode", &mut selected, &labels[..count]).width(width))
            .labelled_by(label.id);
        if response.changed()
            && let Some(mode) = available[selected]
        {
            self.mode = mode;
            self.submitted = false;
        }
    }

    fn runtime_fields(&mut self, ui: &mut egui::Ui) -> bool {
        let mode = self.mode;
        ui.push_id(mode.key(), |ui| match mode {
            RuntimeMode::Browser => {
                ui.weak("Projects need a Localtest runtime. Connect and Coder jobs work without one.");
                true
            }
            RuntimeMode::Native => {
                ui.weak("Uses Localtest installed on this Linux desktop.");
                true
            }
            RuntimeMode::Wsl => self.wsl_field(ui),
            RuntimeMode::Remote => {
                let valid = self.remote.ssh_line(
                    ui,
                    "Linux host SSH destination",
                    self.submitted,
                    Some(&mut self.saved_hosts),
                    |s| mode.validate(s),
                );
                ui.weak("Use a verified host key and working SSH authentication. Localtest runs on that Linux host.");
                valid
            }
        })
        .inner
    }

    fn wsl_field(&mut self, ui: &mut egui::Ui) -> bool {
        self.installed_wsl.poll();
        if matches!(self.installed_wsl, wsl::Installed::Unloaded) {
            self.installed_wsl.refresh(ui.ctx());
        }
        let label = ui.label("Installed WSL distributions");
        let mut valid = false;
        match &self.installed_wsl {
            wsl::Installed::Unloaded => {
                unreachable!("WSL discovery starts when the picker is shown")
            }
            wsl::Installed::Loading(_) => {
                ui.horizontal(|ui| {
                    ui.spinner();
                    ui.label("Reading WSL distributions…");
                });
            }
            wsl::Installed::Ready(names) if names.is_empty() => {
                ui.label("No WSL distributions are installed. Set up a Linux distribution in Windows or choose Remote Linux via SSH.");
            }
            wsl::Installed::Failed(error) => {
                ui.label("Could not list WSL distributions. Check that WSL has an installed distribution, then refresh, or choose Remote Linux via SSH.");
                ui.collapsing("WSL command output", |ui| {
                    ui.monospace(error);
                });
            }
            wsl::Installed::Ready(names) => {
                let selected = if self.distro.is_empty() {
                    "Windows default"
                } else {
                    &self.distro
                };
                egui::ComboBox::from_id_salt("installed-wsl")
                    .width(ui.available_width().min(FIELD_MAX_WIDTH))
                    .selected_text(selected)
                    .show_ui(ui, |ui| {
                        if ui
                            .selectable_label(self.distro.is_empty(), "Windows default")
                            .clicked()
                        {
                            self.distro.clear();
                        }
                        for name in names {
                            if ui.selectable_label(self.distro == *name, name).clicked() {
                                self.distro.clone_from(name);
                            }
                        }
                    })
                    .response
                    .labelled_by(label.id);
                valid = self.distro.is_empty() || names.contains(&self.distro);
                if !valid {
                    error(
                        ui,
                        "That distribution is no longer listed. Choose an installed distribution.",
                    );
                }
                ui.weak("Choose a distribution with Localtest installed and systemd enabled.");
            }
        }
        #[cfg(windows)]
        {
            let missing = match &self.installed_wsl {
                wsl::Installed::Ready(names) => names.is_empty(),
                wsl::Installed::Failed(_) => true,
                _ => false,
            };
            if let Some(script) = &self.wsl_setup_script {
                if (missing || (valid && !self.distro.is_empty()))
                    && ui
                        .add(style::secondary("Run guided Ubuntu setup"))
                        .clicked()
                {
                    let distribution = if missing { "" } else { &self.distro };
                    self.wsl_install_message =
                        Some(match wsl::open_guided_setup(script, distribution) {
                            Ok(()) => "Follow the PowerShell window to finish setup. Return here and refresh distributions.".into(),
                            Err(error) => format!("Could not open guided setup: {error}"),
                        });
                } else if valid && self.distro.is_empty() {
                    ui.weak("Choose Ubuntu by name to run guided setup for that distribution.");
                }
            } else if missing
                && ui
                    .add(style::secondary("Start Ubuntu setup in Windows"))
                    .clicked()
            {
                self.wsl_install_message = Some(match wsl::open_ubuntu_installer() {
                    Ok(()) => "Approve the Windows administrator prompt. Finish any restart or first login, then refresh distributions.".into(),
                    Err(error) => format!("Could not open Windows setup: {error}"),
                });
            }
            if let Some(message) = &self.wsl_install_message {
                ui.label(message);
            }
        }
        if ui
            .add_enabled(
                !matches!(self.installed_wsl, wsl::Installed::Loading(_)),
                style::quiet("Refresh distributions"),
            )
            .clicked()
        {
            self.installed_wsl.refresh(ui.ctx());
        }
        valid
    }

    fn endpoint(&self) -> &str {
        match self.mode {
            RuntimeMode::Wsl => &self.distro,
            RuntimeMode::Remote => self.remote.get().trim(),
            RuntimeMode::Browser | RuntimeMode::Native => "",
        }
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
        validate: impl Fn(&str) -> Option<&'static str>,
    ) -> bool {
        self.edit(ui, label, false, submitted, validate)
    }

    fn ssh_line(
        &mut self,
        ui: &mut egui::Ui,
        label: &str,
        submitted: bool,
        picker: Option<&mut Picker>,
        validate: impl Fn(&str) -> Option<&'static str>,
    ) -> bool {
        let valid = self.line(ui, label, submitted, &validate);
        if let Some(picker) = picker {
            picker.show(ui, &mut self.value);
            validate(&self.value).is_none()
        } else {
            valid
        }
    }

    fn area(&mut self, ui: &mut egui::Ui, label: &str, submitted: bool) -> bool {
        self.edit(ui, label, true, submitted, text_error)
    }

    fn edit(
        &mut self,
        ui: &mut egui::Ui,
        label: &str,
        multiline: bool,
        submitted: bool,
        validate: impl Fn(&str) -> Option<&'static str>,
    ) -> bool {
        ui.vertical(|ui| {
            ui.spacing_mut().item_spacing.y = 4.0;
            let label = ui.label(label);
            let width = ui.available_width().clamp(0.0, FIELD_MAX_WIDTH);
            let mut failure = validate(&self.value);
            let invalid = failure.is_some() && (submitted || self.visited);
            let response = if multiline {
                ui.add(
                    Textarea::new(&mut self.value)
                        .desired_width(width)
                        .monospace(true)
                        .invalid(invalid),
                )
            } else {
                ui.add(style::field(ui, &mut self.value, width).invalid(invalid))
            }
            .labelled_by(label.id);
            if response.lost_focus() && !self.visited {
                self.visited = true;
                ui.ctx().request_repaint();
            }
            if response.changed() {
                failure = validate(&self.value);
            }
            if let Some(message) = failure
                && (submitted || self.visited)
            {
                error(ui, message);
            }
            failure.is_none()
        })
        .inner
    }
}

fn tabs<T: Copy + PartialEq, const N: usize>(
    ui: &mut egui::Ui,
    selected: &mut T,
    choices: [(T, &str); N],
) {
    let labels = choices.map(|(_, label)| label);
    let mut active = choices
        .iter()
        .position(|(tab, _)| *tab == *selected)
        .unwrap_or(0);
    if ui
        .add(Tabs::new(&mut active, &labels).variant(TabsVariant::Line))
        .changed()
    {
        *selected = choices[active].0;
    }
}

fn primary(ui: &mut egui::Ui, ready: bool, label: &str) -> bool {
    ui.add_enabled(ready, style::primary(label)).clicked()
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

fn workspace_error(value: &str) -> Option<&'static str> {
    invalid(
        ssh::bare_host(value.trim()),
        "Enter the Coder workspace name without spaces or a leading dash.",
    )
}

fn mirror_destination_error(value: &str) -> Option<&'static str> {
    if value.trim().is_empty() {
        return None;
    }
    match Destination::parse(value) {
        Some(destination) if destination.mirror_compatible() => None,
        Some(_) => Some(MIRROR_HELP),
        None => Some(DESTINATION_HELP),
    }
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
    fn missing_cli_opens_a_setup_state_without_showing_raw_output() {
        let mut projects = Projects::default();
        projects.finish_list(Report {
            title: "Refresh projects".to_owned(),
            destination: "Native Linux".to_owned(),
            outcome: Outcome {
                success: false,
                output: "Cannot start localtest: No such file or directory\nInstall the Linux companion with companion/install.sh.\n".to_owned(),
            },
        });
        assert!(matches!(
            projects.list,
            ProjectList::Unavailable {
                show_output: false,
                ..
            }
        ));
    }

    #[test]
    fn registration_validates_the_other_tab_before_building_a_request() {
        let mut register = Register {
            name: Field::new("sample"),
            workspace: Field::new("dev"),
            remote: Field::new("/repo/source"),
            port: Field::new("80"),
            ..Register::default()
        };
        assert!(register.submit().is_none());
        assert!(register.tab == RegisterTab::Runtime);

        register.port.value.clear();
        register.workspace.value.clear();
        assert!(register.submit().is_none());
        assert!(register.tab == RegisterTab::Basics);

        register.workspace.value.push_str("dev");
        assert!(register.submit().is_some());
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
