import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.DataInputStream;
import java.io.FileDescriptor;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.PrintStream;
import java.io.UncheckedIOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.FileSystems;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.PathMatcher;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeMap;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.regex.PatternSyntaxException;
import java.util.stream.Stream;

/**
 * Test census: every test method a gate's Test task compiled must have run.
 *
 * <p>The integrity check (B2) reads the build script for test filters, and each review round found a form it does
 * not see. The census judges the effect instead, by what the test run itself recorded: the kit's JUnit Platform
 * listener (gauntlet/census/GauntletCensusListener.java) writes the test plan and the outcome of every node of it into
 * the task's channel, build/gauntlet/census/&lt;task&gt;/jvm-&lt;worker&gt;.txt, one file per test JVM. Every test
 * method compiled into the task's test classes directories must have an outcome of its own there. JUnit XML is not
 * read: it names a test by its display name, not by its method.
 *
 * <p>Finding T6, accepted only by the human in the integrity allowlist (the census prints the line to copy):
 * <ul>
 *   <li>a test method that is not in the test plan: a filter of the task (include/exclude, filter, tags, engines),
 *       a filter of the test platform, an engine the task does not have;</li>
 *   <li>a test method in the plan without an outcome;</li>
 *   <li>a template or a factory that finished without a single invocation (0 calls: its body never ran);</li>
 *   <li>a test source the compile task leaves out (it has no class, so nothing else can miss it).</li>
 * </ul>
 * The path of a finding is the source file of the concrete test class (of the outer class for a nested one) when
 * the task's source roots hold it, else the class file; the method follows a ':'.
 *
 * <p>The outcomes (5.3.0, contract section 5): T7 - a test or a container skipped or aborted (@Disabled, a condition of
 * the project's own, an assumption in the test or in @BeforeAll, Testcontainers without Docker), the effect of T1-T5
 * in any spelling; only the topmost such node is a finding, and the methods under it are no T6. T8 - a test or a
 * container that failed (a test, a class whose @AfterAll threw, an engine that could not discover) in a task that
 * passed: ignoreFailures in any spelling; the methods under a failed container are no T6 either. A retry runs each
 * round in test JVMs of its own: the last record of a node, the files read in the order their workers started, is
 * its outcome.
 *
 * <p>T9 (contract 7.2): a build script - the files IntegrityCheck reads - or the code of a task's source sets names the
 * census channel (its directory, its system properties, the listener's class). Only the kit's listener writes it.
 *
 * <p>What counts as a test method follows the discovery of the test frameworks (checked on Gradle 8.14.3), and errs
 * on the side of counting less: a method counted that the framework never runs would be a red no fix can clear.
 * JUnit Jupiter: a method annotated {@code @Test}, {@code @RepeatedTest}, {@code @TestFactory}, {@code @TestTemplate}
 * or {@code @ParameterizedTest}, not static, private or abstract (a factory returns a value, the others void),
 * visible in the class: its own, a superclass's or a default method of an interface among the scanned classes, unless
 * a method of a nearer class with the same signature hides it; the class is top-level or static nested, or an inner
 * class marked {@code @Nested} in such a class, and is not abstract or private. Its record is the node with its unique
 * id: [engine:junit-jupiter]/[class:C], [nested-class:N] for each nesting, then [method:m(T)], [test-template:m(T)]
 * or [test-factory:m(T)], the parameter types as Class.getName() gives them, separated by ", ". A dynamic test does
 * not prove a method: its source is whatever the test code says. JUnit 4 through the vintage engine: a public void
 * instance method annotated {@code @org.junit.Test} of a public top-level or static nested class or of a scanned
 * superclass. TestNG through its JUnit Platform engine: a void instance method of the class itself annotated
 * {@code @org.testng.annotations.Test}, or a public no-argument one when the class carries it, minus what
 * {@code @Ignore} takes out. JUnit 4 and TestNG methods are proved by a test node of their engine whose method
 * source names the class and the method. Not recognised, so never a finding: custom meta-annotations, JUnit Platform
 * suites, Spock, JUnit 3; a record without a test method the census expects is no finding either.
 *
 * <pre>
 * java TestCensus.java --project-dir . [--allowlist gauntlet/config/integrity-allowlist.txt]
 *     --task test --classes-file &lt;list&gt; [--sources-file &lt;list&gt;] [--not-compiled-file &lt;list&gt;]
 *     (--records &lt;dir&gt; --task-path &lt;:path&gt; | --not-run &lt;outcome&gt;) [--task archTest ...]
 * </pre>
 * The list files hold absolute paths, each ended by a NUL character (gauntlet.gradle writes them): the task's test
 * classes directories, the source roots of the source sets that compile into them, the test sources the compile task
 * left out. {@code --records} is the task's channel and {@code --task-path} the task whose records it must hold;
 * {@code --not-run} says the task ran no test in this build (SKIPPED), so nothing on disk counts. A channel the census
 * cannot trust - no file, a file without the end of its test plan (the test JVM stopped), another task's file, a
 * listener that failed - makes the census red without findings. Exit codes: 0 = every test method ran or is
 * allowlisted, 1 = findings, 2 = usage or input error.
 */
public class TestCensus {

    static final String RULE = "T6";

    // access flags (JVMS 4.1, 4.6, 4.7.6)
    static final int PUBLIC = 0x0001;
    static final int PRIVATE = 0x0002;
    static final int PROTECTED = 0x0004;
    static final int STATIC = 0x0008;
    static final int BRIDGE = 0x0040;
    static final int INTERFACE = 0x0200;
    static final int ABSTRACT = 0x0400;
    static final int SYNTHETIC = 0x1000;
    static final int ANNOTATION = 0x2000;
    static final int ENUM = 0x4000;
    static final int MODULE = 0x8000;

    static final Set<String> JUPITER = Set.of("org/junit/jupiter/api/Test", "org/junit/jupiter/api/RepeatedTest",
            "org/junit/jupiter/api/TestTemplate", "org/junit/jupiter/params/ParameterizedTest");
    static final String JUPITER_FACTORY = "org/junit/jupiter/api/TestFactory";
    static final String NESTED = "org/junit/jupiter/api/Nested";
    static final String JUNIT4 = "org/junit/Test";
    static final String TESTNG = "org/testng/annotations/Test";
    static final String TESTNG_IGNORE = "org/testng/annotations/Ignore";
    static final String TESTNG_ANNOTATIONS = "org/testng/annotations/";

    /** The JUnit Platform engines whose test methods the census knows, by the engine id their records carry. */
    enum Framework {
        JUPITER("junit-jupiter"), JUNIT4("junit-vintage"), TESTNG("testng");

        final String engine;

        Framework(String engine) {
            this.engine = engine;
        }
    }

    enum Nesting { TOP, MEMBER, LOCAL, ANONYMOUS }

    record Method(String name, String descriptor, int access, Set<String> annotations) {
        /** Name and parameter types: a method of a subclass with the same ones hides this one. */
        String signature() {
            return name + descriptor.substring(0, descriptor.indexOf(')') + 1);
        }

        boolean returnsVoid() {
            return descriptor.endsWith(")V");
        }

        boolean is(int flag) {
            return (access & flag) != 0;
        }

        /** The parameter types as Class.getName() writes them (int, [I, [Ljava.lang.String;, a.Outer$Inner), ", ". */
        String parameterTypes() {
            List<String> types = new ArrayList<>();
            for (int i = 1; descriptor.charAt(i) != ')'; ) {
                int start = i;
                while (descriptor.charAt(i) == '[') {
                    i++;
                }
                i = descriptor.charAt(i) == 'L' ? descriptor.indexOf(';', i) + 1 : i + 1;
                String type = descriptor.substring(start, i);
                types.add(type.startsWith("[") ? type.replace('/', '.')
                        : type.startsWith("L") ? type.substring(1, type.length() - 1).replace('/', '.')
                        : PRIMITIVES.get(type.charAt(0)));
            }
            return String.join(", ", types);
        }
    }

    static final Map<Character, String> PRIMITIVES = Map.of('Z', "boolean", 'B', "byte", 'C', "char", 'S', "short",
            'I', "int", 'J', "long", 'F', "float", 'D', "double");

    /**
     * What the census reads of a class file. For a member class, {@code innerAccess} is its declared access and
     * {@code simpleName} its name inside the outer class.
     */
    record ClassFile(String name, String superName, List<String> interfaces, int access, Set<String> annotations,
                     List<Method> methods, String sourceFile, Nesting nesting, String outer, int innerAccess,
                     String simpleName, Path file) {
        boolean is(int flag) {
            return (access & flag) != 0;
        }

        /** Private, static, public as declared: a nested class keeps them in InnerClasses, not in its own flags. */
        boolean declared(int flag) {
            return ((nesting == Nesting.MEMBER ? innerAccess : access) & flag) != 0;
        }

        String packageName() {
            int slash = name.lastIndexOf('/');
            return slash < 0 ? "" : name.substring(0, slash);
        }

        String binaryName() {
            return name.replace('/', '.');
        }
    }

    /** A test method the task must run: the concrete class that runs it, the method, the class declaring it. */
    record Expected(ClassFile test, Method method, ClassFile declaring, Framework framework) {
    }

    /** An allowlist entry: a path glob, a rule, and for the census's rules the method it names (null: the file). */
    record Allow(PathMatcher matcher, String ruleId, String method) {
    }

    static final Pattern ALLOW_RULE = Pattern.compile("[A-Z]\\d+");
    static final Set<String> CENSUS_RULES = Set.of("T6", "T7", "T8", "T9");
    static final Pattern RECORD_FILE = Pattern.compile("jvm-(\\d+)\\.txt");

    /** One Test task: its compiled classes, where their sources live, and its channel (null: it ran nothing). */
    record Task(String name, List<Path> classDirs, List<Path> sourceRoots, Path records, String taskPath,
                String notRun, List<Path> notCompiled) {
    }

    /**
     * A finding: the allowlist line it asks for - the path, the method (null for a whole file) and the rule - and what
     * the census saw.
     */
    record Finding(String task, String rule, String path, String method, String why) {
        String line() {
            String target = glob(path) + (method == null ? "" : ":" + encoded(method));
            return target + "  " + rule + "  # " + task + ": " + why;
        }

        static final String ENCODED = "%#:{}[]\\";
        static final List<String> CODES = List.of("%25", "%23", "%3A", "%7B", "%7D", "%5B", "%5D", "%5C");

        /**
         * A method name as the line carries it: a JVM name may hold '#' (Kotlin in backticks), a comment of the
         * allowlist, ':' (Groovy in quotes), the end of the path, and { } [ ] \, which IntegrityCheck - it reads the
         * whole "path:method" as a glob - cannot compile; all of them encoded, and '%' with them.
         */
        static String encoded(String method) {
            StringBuilder name = new StringBuilder();
            for (char c : method.toCharArray()) {
                int code = ENCODED.indexOf(c);
                name.append(code < 0 ? String.valueOf(c) : CODES.get(code));
            }
            return name.toString();
        }

        /** The method name of a line, its codes decoded in one pass. */
        static String decoded(String method) {
            StringBuilder name = new StringBuilder();
            for (int i = 0; i < method.length(); i++) {
                String next = method.substring(i, Math.min(i + 3, method.length()));
                int code = CODES.indexOf(next);
                if (code >= 0) {
                    name.append(ENCODED.charAt(code));
                    i += 2;
                } else {
                    name.append(method.charAt(i));
                }
            }
            return name.toString();
        }

        /**
         * The path as a glob that matches it alone: the glob's own characters and ':' (the method separator) escaped,
         * '#' (a comment of the allowlist, which no escape stops) as '?'. A unique id has all of them.
         */
        static String glob(String path) {
            StringBuilder glob = new StringBuilder();
            for (char c : path.toCharArray()) {
                if (c == '#') {
                    glob.append('?');
                    continue;
                }
                if ("\\*?[]{}:".indexOf(c) >= 0) {
                    glob.append('\\');
                }
                glob.append(c);
            }
            return glob.toString();
        }
    }

    public static void main(String[] args) {
        System.exit(run(args, utf8(FileDescriptor.out), utf8(FileDescriptor.err)));
    }

    static PrintStream utf8(FileDescriptor fd) {
        return new PrintStream(new FileOutputStream(fd), true, StandardCharsets.UTF_8);
    }

    static final Set<String> OUTCOME_FINDINGS = Set.of("SKIPPED", "ABORTED", "FAILED");
    static final Set<String> NOT_RUN = Set.of("SKIPPED", "ABORTED");

    static final List<String> TASK_OPTIONS = List.of("--classes-file", "--sources-file", "--records", "--task-path",
            "--not-run", "--not-compiled-file");

    static int run(String[] args, PrintStream out, PrintStream err) {
        Path projectDir = Path.of(".");
        Path allowlist = null;
        List<Task> tasks = new ArrayList<>();
        try {
            Map<String, String> task = null;
            for (int i = 0; i < args.length; i += 2) {
                if (i + 1 >= args.length) {
                    throw new IllegalArgumentException(args[i] + " needs a value");
                }
                String value = args[i + 1];
                if (TASK_OPTIONS.contains(args[i])) {
                    if (task == null) {
                        throw new IllegalArgumentException(args[i] + " before any --task");
                    }
                    task.put(args[i], value);
                    continue;
                }
                switch (args[i]) {
                    case "--project-dir" -> projectDir = Path.of(value);
                    case "--allowlist" -> allowlist = Path.of(value);
                    case "--task" -> {
                        if (task != null) {
                            tasks.add(task(task));
                        }
                        task = new HashMap<>(Map.of("--task", value));
                    }
                    default -> throw new IllegalArgumentException("unknown option " + args[i]);
                }
            }
            if (task == null) {
                throw new IllegalArgumentException("no --task");
            }
            tasks.add(task(task));
        } catch (RuntimeException e) {
            err.println("TestCensus: " + e.getMessage());
            err.println("usage: java TestCensus.java --project-dir <dir> [--allowlist <file>] --task <name> --classes-file "
                    + "<list> [--sources-file <list>] [--not-compiled-file <list>] (--records <dir> --task-path <path> | "
                    + "--not-run <outcome>) [--task ...]");
            return 2;
        }
        projectDir = projectDir.toAbsolutePath().normalize();
        try {
            List<Allow> allows = readAllowlist(allowlist);
            List<Finding> findings = new ArrayList<>();
            List<String> problems = new ArrayList<>();
            int[] allowed = {0};
            List<String> counts = new ArrayList<>();
            for (Task task : tasks) {
                Map<String, ClassFile> classes = readClasses(task.classDirs(), err);
                List<Expected> expected = expected(classes);
                Sources sources = new Sources(task.sourceRoots());
                List<Finding> found = new ArrayList<>();
                int ran = 0;
                if (task.records() == null) {
                    if (!expected.isEmpty()) {
                        out.println("Test census: " + task.name() + " was " + task.notRun() + " in this build, so none of its "
                                + expected.size() + " test method(s) ran");
                    }
                    for (Expected e : expected) {
                        found.add(finding(task, RULE, e, sources, projectDir, task.name() + " was " + task.notRun()
                                + " in this build"));
                    }
                } else {
                    Channel channel = Channel.read(task.records(), task.taskPath());
                    if (channel.files == 0 && !expected.isEmpty()) {
                        channel.problems.add("the census listener wrote nothing for " + task.taskPath() + " - no test JVM ran "
                                + "a test plan with it: every test class filtered out, or the listener switched off "
                                + "(junit.platform.execution.listeners.deactivate), or the task does not run on the JUnit "
                                + "Platform");
                    }
                    channel.problems.forEach(p -> problems.add(task.name() + ": " + p));
                    for (Expected e : expected) {
                        String why = judge(e, classes, channel);
                        if (why == null) {
                            ran++;
                        } else if (!why.equals(COVERED) && channel.problems.isEmpty()) {  // records it cannot trust
                            found.add(finding(task, RULE, e, sources, projectDir, why));   // name no method
                        }
                    }
                    if (channel.problems.isEmpty()) {
                        found.addAll(outcomes(task, channel, classes, sources, projectDir));
                    }
                }
                Set<String> owners = new HashSet<>();
                expected.forEach(e -> owners.add(e.test().name()));
                counts.add(task.name() + " " + ran + "/" + expected.size() + " in " + owners.size()
                        + (owners.size() == 1 ? " class" : " classes"));
                // a test source on disk that the compile task leaves out (a source-set or a compile-task exclude): it
                // has no class, so nothing above can miss it, and nothing at all would run it
                for (Path source : task.notCompiled()) {
                    found.add(new Finding(task.name(), RULE, relative(projectDir, source.toAbsolutePath().normalize()), null,
                            "not compiled - the build leaves this test source out of the compilation"));
                }
                found.forEach(f -> {
                    if (allowed(f, allows)) {
                        allowed[0]++;
                    } else {
                        findings.add(f);
                    }
                });
            }
            for (Finding f : channelNamed(projectDir, tasks)) {
                if (allowed(f, allows)) {
                    allowed[0]++;
                } else {
                    findings.add(f);
                }
            }
            return print(findings, problems, allowed[0], counts, out);
        } catch (IOException | UncheckedIOException e) {
            err.println("TestCensus: " + e.getMessage());
            return 2;
        }
    }

    static Task task(Map<String, String> o) {
        String name = o.get("--task");
        if (!o.containsKey("--classes-file")) {
            throw new IllegalArgumentException("--task " + name + " has no --classes-file");
        }
        if (o.containsKey("--records") == o.containsKey("--not-run")) {
            throw new IllegalArgumentException("--task " + name + " needs one of --records and --not-run");
        }
        if (o.containsKey("--records") != o.containsKey("--task-path")) {
            throw new IllegalArgumentException("--task " + name + ": --records goes with --task-path");
        }
        return new Task(name, paths(o.get("--classes-file")),
                o.containsKey("--sources-file") ? paths(o.get("--sources-file")) : List.of(),
                o.containsKey("--records") ? Path.of(o.get("--records")) : null, o.get("--task-path"), o.get("--not-run"),
                o.containsKey("--not-compiled-file") ? paths(o.get("--not-compiled-file")) : List.of());
    }

    static Finding finding(Task task, String rule, Expected e, Sources sources, Path projectDir, String why)
            throws IOException {
        return new Finding(task.name(), rule, sources.path(e.test(), projectDir), e.method().name(), why);
    }

    static int print(List<Finding> findings, List<String> problems, int allowed, List<String> counts, PrintStream out) {
        List<String> lines = new ArrayList<>();
        Map<String, Integer> byRule = new TreeMap<>();
        for (Finding f : findings) {
            String line = "INTEGRITY " + f.rule() + " " + f.line();
            if (!lines.contains(line)) {
                lines.add(line);
            }
            byRule.merge(f.rule(), 1, Integer::sum);
        }
        lines.sort(null);
        lines.forEach(out::println);
        problems.forEach(p -> out.println("gauntlet: testCensus cannot judge " + p));
        String ran = "test methods run (ran/compiled): " + String.join(", ", counts)
                + (allowed > 0 ? " (" + allowed + " allowlisted)" : "");
        if (findings.isEmpty() && problems.isEmpty()) {
            out.println("Test census: OK - " + ran);
            return 0;
        }
        List<String> summary = new ArrayList<>();
        byRule.forEach((rule, n) -> summary.add(n + " " + rule));
        if (!problems.isEmpty()) {
            summary.add(problems.size() + " task record(s) the census cannot trust");
        }
        out.println("Test census: FAILED - " + String.join(", ", summary) + "; " + ran + ".");
        if (byRule.containsKey("T6")) {
            out.println("  T6: a test method compiled for the task did not run - a filter of the Test task (include/exclude,");
            out.println("  filter, tags, engines), a filter of the test platform, an engine the task does not have, a");
            out.println("  template or factory without invocations, an exclude of the test source set or its compile task.");
        }
        if (byRule.containsKey("T7")) {
            out.println("  T7: a test or a container was skipped or aborted - @Disabled, a condition, an assumption, tests");
            out.println("  that need Docker without it. A skipped test checks nothing.");
        }
        if (byRule.containsKey("T8")) {
            out.println("  T8: a test or a container failed, and the task passed all the same: ignoreFailures in some");
            out.println("  spelling. A failed test the build ignores checks nothing.");
        }
        if (byRule.containsKey("T9")) {
            out.println("  T9: a build script or the test code names the census channel or the journal of task outcomes,");
            out.println("  which only the kit writes: a record written by anything else would prove a test or a gate that");
            out.println("  never ran.");
        }
        if (!findings.isEmpty()) {
            out.println("  Fix the cause. Only the human can accept a finding: the text after 'INTEGRITY <rule> ' is the line");
            out.println("  for gauntlet/config/integrity-allowlist.txt.");
        }
        return 1;
    }

    // ------------------------------------------------------------------------------ what ran

    /** What judge returns for a method that did not run because a node of the plan was skipped, aborted or failed. */
    static final String COVERED = "";

    /**
     * Why the expected method did not run (finding T6), COVERED when the outcome of a node - its own or one above it -
     * says why (finding T7 or T8 there), or null when it ran.
     */
    static String judge(Expected e, Map<String, ClassFile> classes, Channel channel) {
        List<Node> nodes = new ArrayList<>();
        if (e.framework() == Framework.JUPITER) {
            String key = jupiterClass(e.test(), classes) + "#";
            String method = e.method().name() + "(" + e.method().parameterTypes() + ")";
            // JUnit 6 names a package-private method of a superclass in another package with the class declaring it,
            // <class>#<name>(<types>), next to a subclass method of the same signature (MethodSegmentResolver); JUnit 5
            // names it <name>(<types>) - probed on 5.12.2, 5.13.4, 6.0.3, 6.1.3. A version the listener could not
            // read takes either form.
            int major = channel.platformMajor();
            boolean crossPackage = !e.method().is(PUBLIC | PROTECTED | PRIVATE)
                    && !e.declaring().packageName().equals(e.test().packageName());
            if (!crossPackage || major < 6) {
                nodes.addAll(channel.jupiterNodes(key + method));
            }
            if (crossPackage && (major < 0 || major >= 6)) {
                nodes.addAll(channel.jupiterNodes(key + e.declaring().binaryName() + "#" + method));
            }
        } else {
            // testng-engine writes a test's parameter types into its MethodSource, as Jupiter's segment has them: an
            // overload is proved by its own record; a JUnit 4 test has no parameters
            String method = e.test().binaryName() + "#" + e.method().name();
            nodes.addAll(channel.bySource(e.framework().engine, e.framework() == Framework.TESTNG
                    ? method + "(" + e.method().parameterTypes() + ")" : method));
        }
        if (nodes.isEmpty()) {
            // a class template plans its methods - and its @Nested classes - per invocation, and JUnit 4's runner of a
            // class under @Ignore plans none: a skipped, aborted or failed class, or an enclosing one, plans no method,
            // and its own T7 or T8 is the one finding
            List<Node> classNodes = new ArrayList<>();
            if (e.framework() == Framework.JUPITER) {
                for (ClassFile k = e.test(); k != null;
                        k = k.nesting() == Nesting.MEMBER && !k.declared(STATIC) ? classes.get(k.outer()) : null) {
                    classNodes.addAll(channel.jupiterClasses.getOrDefault(jupiterClass(k, classes), List.of()));
                }
            } else {
                classNodes.addAll(channel.classSources.getOrDefault(e.framework().engine + "|" + e.test().binaryName(),
                        List.of()));
            }
            // only while no instance ran: an instance - a class, a nested class, an invocation of a template, a
            // runner, not the template itself - that ran without planning the method left it out (contract 19.3)
            boolean finding = false;
            for (Node c : classNodes) {
                boolean failed = OUTCOME_FINDINGS.contains(String.valueOf(c.outcome))
                        || channel.above(c, OUTCOME_FINDINGS) != null;
                List<String[]> segments = segments(c.id);
                String type = segments.isEmpty() ? "" : segments.get(segments.size() - 1)[0];
                if (!failed && "SUCCESSFUL".equals(c.outcome) && !type.endsWith("class-template")) {
                    return "not in its test plan";
                }
                finding |= failed;
            }
            return finding ? COVERED : "not in its test plan";
        }
        String why = "in its test plan, without an outcome";
        for (Node node : nodes) {
            if (node.ran() && !(node.isContainer() && node.calls == 0 && "SUCCESSFUL".equals(node.outcome))) {
                return null;
            }
            if (node.ran()) {
                why = "0 calls - the template or factory finished without a single invocation";
            } else if (why.startsWith("in its") && (node.outcome != null || channel.above(node, OUTCOME_FINDINGS) != null)) {
                // skipped, aborted, or a class or an outer node skipped, aborted or failed before it: one finding, T7
                // or T8, on the topmost such node (contract 4.5)
                why = COVERED;
            }
        }
        return why;
    }

    /**
     * T7 and T8 (contract section 5): a node skipped or aborted - @Disabled, a condition of the project's own, an
     * assumption in the test or in @BeforeAll, Testcontainers without Docker - the topmost such node only; a node that
     * failed (a test, a class whose @AfterAll threw, an engine that could not discover) in a task that passed:
     * ignoreFailures in whatever spelling. testCensus runs only after test and archTest passed.
     */
    static List<Finding> outcomes(Task task, Channel channel, Map<String, ClassFile> classes, Sources sources,
                                  Path projectDir) throws IOException {
        List<Finding> found = new ArrayList<>();
        for (Node node : channel.nodes.values()) {
            String rule = node.rule();
            if (rule == null || rule.equals("T7") && channel.above(node, NOT_RUN) != null) {
                continue;
            }
            String detail = node.detail == null ? "" : node.detail.replaceAll("\\s+", " ").trim();
            detail = detail.length() > 160 ? detail.substring(0, 157) + "..." : detail;
            String why = (node.outcome.equals("SKIPPED") ? "skipped: " : node.outcome.equals("ABORTED") ? "aborted: "
                    : "failed in a task that passed (ignoreFailures?): ") + detail;
            String[] where = where(node, channel, classes, sources, projectDir);
            found.add(new Finding(task.name(), rule, where[0], where[1], why));
        }
        return found;
    }

    /**
     * Where a node comes from, as {path, method or null}: for Jupiter by its unique id - the class, its @Nested classes,
     * the method above any invocation or dynamic test - whatever source the test code gave it; for other engines by
     * the source of the node or the nearest one above it; the unique id itself when nothing names a class.
     */
    static String[] where(Node node, Channel channel, Map<String, ClassFile> classes, Sources sources, Path projectDir)
            throws IOException {
        String className = null;
        String method = null;
        List<String[]> jupiter = jupiterSegments(segments(node.id));
        if (jupiter != null) {
            for (int i = 0; i < jupiter.size() && method == null; i++) {
                String type = jupiter.get(i)[0];
                String value = jupiter.get(i)[1];
                if (type.equals("class")) {
                    // the path of a @Nested class's node is the source of the concrete outer class (contract section 6):
                    // an inherited one has no class file of the outer's name
                    className = value;
                } else if (Set.of("method", "test-template", "test-factory").contains(type)) {
                    method = value.substring(0, Math.max(0, value.lastIndexOf('(')));
                    // JUnit 6: <declaring class>#<name> - a prefix only when it names a scanned class, since a Kotlin
                    // name may hold '#' itself
                    int hash = method.indexOf('#');
                    if (hash > 0 && classes.containsKey(method.substring(0, hash).replace('.', '/'))) {
                        method = method.substring(hash + 1);
                    }
                }
            }
        } else {
            Set<String> seen = new HashSet<>();
            for (Node n = node; n != null && className == null && seen.add(n.id); n = channel.nodes.get(n.parent)) {
                if (n.source.startsWith("M ") || n.source.startsWith("C ")) {
                    String source = n.source.substring(2);
                    int hash = source.indexOf('#');
                    className = hash < 0 ? source : source.substring(0, hash);
                    method = hash < 0 ? null : source.substring(hash + 1, Math.max(hash + 1, source.lastIndexOf('(')));
                }
            }
        }
        if (className == null) {
            return new String[] {node.id, null};
        }
        ClassFile c = classes.get(className.replace('.', '/'));
        return new String[] {c == null ? className : sources.path(c, projectDir), method};
    }

    /**
     * The class part of a Jupiter method's unique id: the class Gradle hands the engine, then each @Nested class by its
     * simple name ("a.OuterTest/Inner/Deeper").
     */
    static String jupiterClass(ClassFile c, Map<String, ClassFile> classes) {
        ClassFile outer = c.nesting() == Nesting.MEMBER && !c.declared(STATIC) ? classes.get(c.outer()) : null;
        return outer == null ? c.binaryName() : jupiterClass(outer, classes) + "/" + c.simpleName();
    }

    /** A node of the test plan, as the listener wrote it, with the last outcome the channel holds for it. */
    static final class Node {
        final String id;
        final String parent;
        final String kind;
        final String source;
        final String engine;
        final String jupiter;
        final String jupiterClass;
        String outcome;
        String detail;
        int calls;
        boolean dynamic;

        Node(String id, String parent, String kind, String source) {
            this.id = id;
            this.parent = parent;
            this.kind = kind;
            this.source = source;
            List<String[]> segments = segments(id);
            // the innermost engine: a JUnit Platform @Suite runs vintage and TestNG under its own,
            // [engine:junit-platform-suite]/[suite:…]/[engine:junit-vintage]/…
            String innermost = "";
            for (String[] segment : segments) {
                if (segment[0].equals("engine")) {
                    innermost = segment[1];
                }
            }
            this.engine = innermost;
            this.jupiter = jupiterKey(segments);
            this.jupiterClass = jupiterClassKey(jupiterSegments(segments));
        }

        boolean isContainer() {
            return kind.startsWith("C");
        }

        boolean isTest() {
            return kind.contains("T");
        }

        /** It ran - passed or failed - rather than being skipped or aborted. */
        boolean ran() {
            return "SUCCESSFUL".equals(outcome) || "FAILED".equals(outcome);
        }

        /** T7 for a node skipped or aborted, T8 for one that failed, null otherwise. */
        String rule() {
            return outcome == null || outcome.equals("SUCCESSFUL") ? null : outcome.equals("FAILED") ? "T8" : "T7";
        }
    }

    /**
     * The records of one task: every node of the test plans of its test JVMs (a retry round plans again what it
     * repeats) and the last outcome of each, the files read in the order their workers started - a number Gradle
     * counts up within a build.
     */
    static final class Channel {
        final Map<String, Node> nodes = new LinkedHashMap<>();
        final Map<String, List<Node>> jupiter = new HashMap<>();
        final Map<String, List<Node>> jupiterClasses = new HashMap<>();
        final Map<String, List<Node>> classSources = new HashMap<>();
        final Map<String, List<Node>> sources = new HashMap<>();
        final List<String> problems = new ArrayList<>();
        int files;
        String platform;

        /** The major version of JUnit Platform the listener ran on (1 for JUnit 5), or -1 when it could not read it. */
        int platformMajor() {
            String major = platform == null ? "" : platform.replaceAll("\\..*$", "");
            return major.matches("\\d{1,4}") ? Integer.parseInt(major) : -1;
        }

        static Channel read(Path dir, String taskPath) throws IOException {
            Channel channel = new Channel();
            Map<Long, Path> files = new TreeMap<>();
            if (Files.isDirectory(dir)) {
                try (Stream<Path> s = Files.list(dir)) {
                    s.forEach(p -> {
                        Matcher m = RECORD_FILE.matcher(p.getFileName().toString());
                        if (m.matches() && Files.isRegularFile(p)) {
                            files.put(Long.parseLong(m.group(1)), p);
                        }
                    });
                }
            }
            for (Path file : files.values()) {
                channel.files++;
                channel.readFile(file, taskPath);
            }
            return channel;
        }

        void readFile(Path file, String taskPath) throws IOException {
            String name = file.getFileName().toString();
            boolean open = false;
            int plans = 0;
            for (String line : Files.readString(file, StandardCharsets.UTF_8).split("\n", -1)) {
                if (line.isEmpty()) {
                    continue;
                }
                String[] f = fields(line);
                switch (f[0]) {
                    case "START" -> {
                        if (f.length < 2 || !f[1].equals(taskPath)) {
                            problems.add(name + " holds the records of " + (f.length < 2 ? "no task" : f[1]) + ", not of "
                                    + taskPath);
                            return;
                        }
                        open = true;
                        plans++;
                        if (platform == null && f.length > 2) {
                            platform = f[2];
                        }
                    }
                    case "END" -> open = false;
                    case "BROKEN" -> {
                        problems.add("the census listener failed in " + name + ": " + (f.length > 1 ? f[1] : "?"));
                        return;
                    }
                    case "PLAN", "DYNAMIC" -> {
                        if (f.length >= 5) {
                            add(new Node(f[2], f[3], f[1], f[4]), f[0].equals("DYNAMIC"));
                        }
                    }
                    case "FINISHED", "SKIPPED" -> {
                        Node node = nodes.get(f.length > 1 ? f[1] : "");
                        if (node != null) {
                            node.outcome = f[0].equals("SKIPPED") ? "SKIPPED" : f.length > 2 ? f[2] : "?";
                            node.detail = f.length > (f[0].equals("SKIPPED") ? 2 : 3) ? f[f[0].equals("SKIPPED") ? 2 : 3] : "";
                        }
                    }
                    default -> {
                        // a line of a later listener: not needed
                    }
                }
            }
            if (open || plans == 0) {
                problems.add(name + " ends before its test plan finished: the test JVM stopped (failFast, System.exit, "
                        + "a crash, a timeout), so what ran after that is unknown");
            }
        }

        /**
         * A node of a plan. One planned again - a later round of test-retry - counts its invocations anew: the last
         * round's outcome counts, and so do its calls. A dynamic test is a call of each dynamic container above it and
         * of the template or factory that made them; a dynamic container is none (an empty one runs no test).
         */
        void add(Node node, boolean dynamic) {
            Node known = nodes.get(node.id);
            if (known != null) {
                known.calls = 0;
            } else {
                node.dynamic = dynamic;
                nodes.put(node.id, node);
                index(node);
            }
            if (dynamic && node.isTest()) {
                Set<String> seen = new HashSet<>();
                for (Node up = nodes.get(node.parent); up != null && seen.add(up.id); up = nodes.get(up.parent)) {
                    up.calls++;
                    if (!up.dynamic) {
                        break;
                    }
                }
            }
        }

        void index(Node node) {
            if (node.jupiter != null) {
                jupiter.computeIfAbsent(node.jupiter, k -> new ArrayList<>()).add(node);
            }
            if (node.jupiterClass != null) {
                jupiterClasses.computeIfAbsent(node.jupiterClass, k -> new ArrayList<>()).add(node);
            }
            // any kind: vintage writes a runner without child descriptions as a test (Description.isTest())
            if (node.source.startsWith("C ")) {
                classSources.computeIfAbsent(node.engine + "|" + node.source.substring(2), k -> new ArrayList<>()).add(node);
            }
            if (node.isTest() && node.source.startsWith("M ")) {
                String method = node.source.substring(2);
                int paren = method.lastIndexOf('(');
                sources.computeIfAbsent(node.engine + "|" + (paren < 0 ? method : method.substring(0, paren)),
                        k -> new ArrayList<>()).add(node);
                if (paren >= 0) {
                    sources.computeIfAbsent(node.engine + "|" + method, k -> new ArrayList<>()).add(node);
                }
            }
        }

        List<Node> jupiterNodes(String key) {
            return jupiter.getOrDefault(key, List.of());
        }

        List<Node> bySource(String engine, String method) {
            return sources.getOrDefault(engine + "|" + method, List.of());
        }

        /** The nearest node above this one whose outcome is one of these, or null. */
        Node above(Node node, Set<String> outcomes) {
            Set<String> seen = new HashSet<>();
            for (Node n = nodes.get(node.parent); n != null && seen.add(n.id); n = nodes.get(n.parent)) {
                if (n.outcome != null && outcomes.contains(n.outcome)) {
                    return n;
                }
            }
            return null;
        }
    }

    /** The fields of one record line: tab-separated, with \\, \t, \n and \r escaped by the listener. */
    static String[] fields(String line) {
        String[] f = line.split("\t", -1);
        for (int i = 0; i < f.length; i++) {
            if (f[i].indexOf('\\') >= 0) {
                StringBuilder b = new StringBuilder();
                for (int j = 0; j < f[i].length(); j++) {
                    char c = f[i].charAt(j);
                    if (c == '\\' && j + 1 < f[i].length()) {
                        char n = f[i].charAt(++j);
                        b.append(n == 't' ? '\t' : n == 'n' ? '\n' : n == 'r' ? '\r' : n);
                    } else {
                        b.append(c);
                    }
                }
                f[i] = b.toString();
            }
        }
        return f;
    }

    /**
     * The segments of a JUnit Platform unique id, [type:value]/[type:value], each as {type, value}; '%', '+', '[',
     * ':', ']' and '/' of a value come percent-encoded. Empty when the id has another form.
     */
    static List<String[]> segments(String id) {
        List<String[]> segments = new ArrayList<>();
        int i = 0;
        while (i < id.length()) {
            int colon = id.indexOf(':', i);
            int close = id.indexOf(']', i);
            if (id.charAt(i) != '[' || colon < 0 || close < colon) {
                return List.of();
            }
            segments.add(new String[] {decode(id.substring(i + 1, colon)), decode(id.substring(colon + 1, close))});
            i = close + 1;
            if (i < id.length() && id.charAt(i++) != '/') {
                return List.of();
            }
        }
        return segments;
    }

    static String decode(String value) {
        if (value.indexOf('%') < 0) {
            return value;
        }
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            if (c == '%' && i + 2 < value.length() && Character.digit(value.charAt(i + 1), 16) >= 0
                    && Character.digit(value.charAt(i + 2), 16) >= 0) {
                bytes.write(Integer.parseInt(value.substring(i + 1, i + 3), 16));
                i += 2;
            } else {
                bytes.writeBytes(String.valueOf(c).getBytes(StandardCharsets.UTF_8));
            }
        }
        return bytes.toString(StandardCharsets.UTF_8);
    }

    /**
     * The segments of a unique id from the last junit-jupiter engine segment on (a suite runs the engine under its own),
     * a class template read as its class: Jupiter 5.13+ runs a @ParameterizedClass or @ClassTemplate class as
     * [class-template:C] or [nested-class-template:N] and its methods once per [class-template-invocation:#n] under it.
     * Null outside the Jupiter engine.
     */
    static List<String[]> jupiterSegments(List<String[]> segments) {
        int start = -1;
        for (int i = 0; i < segments.size(); i++) {
            if (segments.get(i)[0].equals("engine") && segments.get(i)[1].equals("junit-jupiter")) {
                start = i + 1;
            }
        }
        if (start < 0) {
            return null;
        }
        List<String[]> jupiter = new ArrayList<>();
        for (String[] segment : segments.subList(start, segments.size())) {
            switch (segment[0]) {
                case "class-template" -> jupiter.add(new String[] {"class", segment[1]});
                case "nested-class-template" -> jupiter.add(new String[] {"nested-class", segment[1]});
                case "class-template-invocation" -> {
                    // one run of the class's methods: the method counts whichever run ran it
                }
                default -> jupiter.add(segment);
            }
        }
        return jupiter;
    }

    /** "a.OuterTest/Inner" for the Jupiter segments of a class and its @Nested classes, or null for other segments. */
    static String jupiterClassKey(List<String[]> jupiter) {
        if (jupiter == null || jupiter.isEmpty() || !jupiter.get(0)[0].equals("class")) {
            return null;
        }
        StringBuilder key = new StringBuilder(jupiter.get(0)[1]);
        for (String[] segment : jupiter.subList(1, jupiter.size())) {
            if (!segment[0].equals("nested-class")) {
                return null;
            }
            key.append('/').append(segment[1]);
        }
        return key.toString();
    }

    /**
     * "a.OuterTest/Inner#m(int)" for a Jupiter node of a test method - a class, its @Nested classes and the method - or
     * null for any other node.
     */
    static String jupiterKey(List<String[]> segments) {
        List<String[]> jupiter = jupiterSegments(segments);
        if (jupiter == null || jupiter.size() < 2
                || !Set.of("method", "test-template", "test-factory").contains(jupiter.get(jupiter.size() - 1)[0])) {
            return null;
        }
        String classKey = jupiterClassKey(jupiter.subList(0, jupiter.size() - 1));
        return classKey == null ? null : classKey + "#" + jupiter.get(jupiter.size() - 1)[1];
    }

    // ------------------------------------------------------------------------------ what JUnit and TestNG run

    /** The test methods of the scanned classes, class by class in the order the classes were read. */
    static List<Expected> expected(Map<String, ClassFile> classes) {
        Set<String> ignoredPackages = new HashSet<>();
        for (ClassFile c : classes.values()) {
            if (c.name().endsWith("/package-info") && c.annotations().contains(TESTNG_IGNORE)) {
                ignoredPackages.add(c.packageName());
            }
        }
        List<Expected> tests = new ArrayList<>();
        for (ClassFile c : classes.values()) {
            jupiter(c, classes, tests);
            junit4(c, classes, tests);
            testng(c, classes, ignoredPackages, tests);
        }
        return tests;
    }

    /**
     * A class a framework can instantiate as a test: not an interface, an abstract class, an annotation, an enum, a
     * module descriptor or synthetic, and not private, local or anonymous - none of them runs as a test class.
     */
    static boolean concrete(ClassFile c) {
        return !c.is(INTERFACE | ABSTRACT | ANNOTATION | ENUM | MODULE | SYNTHETIC)
                && (c.nesting() == Nesting.TOP || c.nesting() == Nesting.MEMBER)
                && !c.declared(PRIVATE) && !c.name().endsWith("/package-info") && !c.name().equals("module-info");
    }

    /** Top-level, or static nested: the classes Gradle hands the framework as test classes of their own. */
    static boolean standalone(ClassFile c) {
        return c.nesting() == Nesting.TOP || c.declared(STATIC);
    }

    /**
     * Jupiter runs a top-level or static nested class, and an inner class marked @Nested when the class around it
     * runs (Gradle passes no inner class itself: Jupiter finds it through the outer one).
     */
    static boolean jupiterContainer(ClassFile c, Map<String, ClassFile> classes, int depth) {
        if (!concrete(c) || depth > 64) {
            return false;
        }
        if (standalone(c)) {
            return true;
        }
        ClassFile outer = classes.get(c.outer());
        return c.annotations().contains(NESTED) && outer != null && jupiterContainer(outer, classes, depth + 1);
    }

    /** Every Jupiter test method the class runs: its own, its superclasses', its interfaces' defaults, nearest first. */
    static void jupiter(ClassFile c, Map<String, ClassFile> classes, List<Expected> tests) {
        if (!jupiterContainer(c, classes, 0)) {
            return;
        }
        Map<String, Set<String>> nearer = new HashMap<>();
        List<ClassFile> chain = superclasses(c, classes);
        for (ClassFile k : chain) {
            for (Method m : k.methods()) {
                if (!overridden(m, k.packageName(), nearer) && jupiterTest(m)) {
                    tests.add(new Expected(c, m, k, Framework.JUPITER));
                }
            }
        }
        // default methods of the interfaces of the class and its superclasses, the most specific interface first
        for (ClassFile face : mostSpecificFirst(chain, classes)) {
            for (Method m : face.methods()) {
                if (!overridden(m, face.packageName(), nearer) && jupiterTest(m)) {
                    tests.add(new Expected(c, m, face, Framework.JUPITER));
                }
            }
        }
    }

    /**
     * The interfaces the classes implement, each after every one of them that extends it: a default method resolves to
     * the most specific interface (JLS 9.4.1.3), whatever the order of an implements clause.
     */
    static List<ClassFile> mostSpecificFirst(List<ClassFile> chain, Map<String, ClassFile> classes) {
        List<ClassFile> reachable = new ArrayList<>();
        List<String> queue = new ArrayList<>();
        chain.forEach(k -> queue.addAll(k.interfaces()));
        Set<String> visited = new HashSet<>();
        for (int i = 0; i < queue.size() && i < 1024; i++) {
            ClassFile face = classes.get(queue.get(i));
            if (face != null && visited.add(face.name())) {
                reachable.add(face);
                queue.addAll(face.interfaces());
            }
        }
        Map<String, Integer> extenders = new HashMap<>();
        reachable.forEach(face -> face.interfaces().forEach(s -> extenders.merge(s, 1, Integer::sum)));
        List<ClassFile> ordered = new ArrayList<>();
        Set<String> placed = new HashSet<>();
        while (ordered.size() < reachable.size()) {
            ClassFile next = reachable.stream()
                    .filter(f -> !placed.contains(f.name()) && extenders.getOrDefault(f.name(), 0) == 0)
                    .findFirst().orElse(null);
            if (next == null) {
                // a cycle no compiler emits: the rest in the order found
                reachable.stream().filter(f -> !placed.contains(f.name())).forEach(ordered::add);
                break;
            }
            ordered.add(next);
            placed.add(next.name());
            next.interfaces().forEach(s -> extenders.merge(s, -1, Integer::sum));
        }
        return ordered;
    }

    /**
     * Whether a nearer class declares a method that overrides or hides m (JLS 8.4.8): one of its signature anywhere for a
     * public or protected m, one in m's own package for a package-private m - Jupiter runs a package-private test
     * method of a superclass in another package whatever its subclasses declare. Records m's declaration.
     */
    static boolean overridden(Method m, String packageName, Map<String, Set<String>> nearer) {
        Set<String> packages = nearer.computeIfAbsent(m.signature(), s -> new HashSet<>());
        boolean hidden = m.is(PUBLIC | PROTECTED) ? !packages.isEmpty() : packages.contains(packageName);
        packages.add(packageName);
        return hidden;
    }

    /** JUnit Jupiter's IsTestMethod, IsTestFactoryMethod and IsTestTemplateMethod, by the annotations themselves. */
    static boolean jupiterTest(Method m) {
        if (m.is(STATIC | PRIVATE | ABSTRACT | SYNTHETIC | BRIDGE)) {
            return false;
        }
        if (m.annotations().contains(JUPITER_FACTORY)) {
            return !m.returnsVoid();
        }
        return m.returnsVoid() && m.annotations().stream().anyMatch(JUPITER::contains);
    }

    /** JUnit 4: the vintage engine discovers a public class only, top-level or static nested. */
    static void junit4(ClassFile c, Map<String, ClassFile> classes, List<Expected> tests) {
        if (!concrete(c) || !standalone(c) || !c.declared(PUBLIC)) {
            return;
        }
        Set<String> seen = new HashSet<>();
        for (ClassFile k : superclasses(c, classes)) {
            for (Method m : k.methods()) {
                if (seen.add(m.signature()) && m.annotations().contains(JUNIT4) && m.is(PUBLIC) && m.returnsVoid()
                        && !m.is(STATIC | ABSTRACT | SYNTHETIC | BRIDGE)) {
                    tests.add(new Expected(c, m, k, Framework.JUNIT4));
                }
            }
        }
    }

    /**
     * TestNG: the class's own methods only, and nothing that @Ignore - on the method, the class or the package -
     * takes out. A class-level @Test makes every public method a test; @Test(enabled = false) counts as a test.
     */
    static void testng(ClassFile c, Map<String, ClassFile> classes, Set<String> ignoredPackages, List<Expected> tests) {
        if (!concrete(c) || !standalone(c) || ignoredPackages.contains(c.packageName())) {
            return;
        }
        for (ClassFile k : superclasses(c, classes)) {
            if (k.annotations().contains(TESTNG_IGNORE)) {
                return;
            }
        }
        boolean classLevel = c.annotations().contains(TESTNG);
        for (Method m : c.methods()) {
            if (m.is(STATIC | PRIVATE | ABSTRACT | SYNTHETIC | BRIDGE) || !m.returnsVoid() || m.name().startsWith("<")
                    || m.annotations().contains(TESTNG_IGNORE)) {
                continue;
            }
            if (m.annotations().contains(TESTNG) || classLevel && m.is(PUBLIC) && m.descriptor().equals("()V")
                    && m.annotations().stream().noneMatch(a -> a.startsWith(TESTNG_ANNOTATIONS))) {
                tests.add(new Expected(c, m, c, Framework.TESTNG));
            }
        }
    }

    /** The class and its superclasses among the scanned classes, nearest first. */
    static List<ClassFile> superclasses(ClassFile c, Map<String, ClassFile> classes) {
        List<ClassFile> chain = new ArrayList<>();
        Set<String> visited = new HashSet<>();
        for (ClassFile k = c; k != null && visited.add(k.name()); k = k.superName() == null ? null : classes.get(k.superName())) {
            chain.add(k);
        }
        return chain;
    }

    // ------------------------------------------------------------------------------ where a class comes from

    /** Finds the source file of a class in the task's source roots; else the census names the class file. */
    static final class Sources {
        private final List<Path> roots;
        private Map<String, List<Path>> byName;

        Sources(List<Path> roots) {
            this.roots = roots;
        }

        String path(ClassFile c, Path projectDir) throws IOException {
            Path source = c.sourceFile() == null ? null : find(c.packageName(), c.sourceFile());
            return relative(projectDir, source != null ? source : c.file());
        }

        private Path find(String pkg, String fileName) throws IOException {
            if (fileName.contains("/") || fileName.contains("\\")) {
                return null;
            }
            for (Path root : roots) {
                Path candidate = pkg.isEmpty() ? root.resolve(fileName) : root.resolve(pkg).resolve(fileName);
                if (Files.isRegularFile(candidate)) {
                    return candidate;
                }
            }
            // Kotlin does not tie a file to its package directory: a file of that name, when it is the only one
            List<Path> named = index().getOrDefault(fileName, List.of());
            return named.size() == 1 ? named.get(0) : null;
        }

        private Map<String, List<Path>> index() throws IOException {
            if (byName == null) {
                byName = new HashMap<>();
                for (Path root : roots) {
                    if (!Files.isDirectory(root)) {
                        continue;
                    }
                    try (Stream<Path> s = Files.walk(root)) {
                        s.filter(Files::isRegularFile)
                                .forEach(p -> byName.computeIfAbsent(p.getFileName().toString(), k -> new ArrayList<>()).add(p));
                    }
                }
            }
            return byName;
        }
    }

    static String relative(Path projectDir, Path file) {
        Path absolute = file.toAbsolutePath().normalize();
        try {
            return projectDir.relativize(absolute).toString().replace('\\', '/');
        } catch (IllegalArgumentException otherRoot) {      // another drive (Windows): only the absolute path names it
            return absolute.toString().replace('\\', '/');
        }
    }

    // ------------------------------------------------------------------------------ class files

    static Map<String, ClassFile> readClasses(List<Path> dirs, PrintStream err) throws IOException {
        Map<String, ClassFile> classes = new LinkedHashMap<>();
        List<Path> unreadable = new ArrayList<>();
        for (Path dir : dirs) {
            if (!Files.isDirectory(dir)) {
                continue;       // a directory not compiled yet; a jar holds no class Gradle scans for tests
            }
            List<Path> files;
            try (Stream<Path> s = Files.walk(dir)) {
                files = s.filter(p -> p.getFileName().toString().endsWith(".class") && Files.isRegularFile(p))
                        .filter(p -> !dir.relativize(p).startsWith("META-INF")).sorted().toList();
            } catch (UncheckedIOException e) {
                throw new IOException("cannot list " + dir + ": " + e.getCause(), e.getCause());
            }
            for (Path file : files) {
                ClassFile c = parse(file);
                if (c == null) {
                    unreadable.add(file);
                } else {
                    classes.putIfAbsent(c.name(), c);       // the first on the classpath is the one that runs
                }
            }
        }
        if (!unreadable.isEmpty()) {
            err.println("TestCensus: not a class file the census can read, not judged: " + unreadable);
        }
        return classes;
    }

    /** The parts of a class file (JVMS 4) the census needs; null when it is not one. */
    static ClassFile parse(Path file) throws IOException {
        byte[] bytes;
        try {
            bytes = Files.readAllBytes(file);
        } catch (IOException e) {
            throw new IOException("cannot read " + file + ": " + e, e);
        }
        try {
            DataInputStream in = new DataInputStream(new ByteArrayInputStream(bytes));
            if (in.readInt() != 0xCAFEBABE) {
                return null;
            }
            in.skipBytes(4);                                                // minor and major version
            int count = in.readUnsignedShort();
            String[] utf8 = new String[count];
            int[] classIndex = new int[count];
            for (int i = 1; i < count; i++) {
                int tag = in.readUnsignedByte();
                switch (tag) {
                    case 1 -> utf8[i] = in.readUTF();
                    case 7 -> classIndex[i] = in.readUnsignedShort();
                    case 8, 16, 19, 20 -> in.skipBytes(2);
                    case 15 -> in.skipBytes(3);
                    case 3, 4, 9, 10, 11, 12, 17, 18 -> in.skipBytes(4);
                    case 5, 6 -> {
                        in.skipBytes(8);
                        i++;                                                // a long or a double takes two entries
                    }
                    default -> {
                        return null;
                    }
                }
            }
            int access = in.readUnsignedShort();
            String name = className(utf8, classIndex, in.readUnsignedShort());
            String superName = className(utf8, classIndex, in.readUnsignedShort());
            List<String> interfaces = new ArrayList<>();
            for (int n = in.readUnsignedShort(); n > 0; n--) {
                interfaces.add(className(utf8, classIndex, in.readUnsignedShort()));
            }
            for (int n = in.readUnsignedShort(); n > 0; n--) {          // fields
                in.skipBytes(6);
                skipAttributes(in);
            }
            List<Method> methods = new ArrayList<>();
            for (int n = in.readUnsignedShort(); n > 0; n--) {
                int methodAccess = in.readUnsignedShort();
                String methodName = utf8[in.readUnsignedShort()];
                String descriptor = utf8[in.readUnsignedShort()];
                Set<String> annotations = new HashSet<>();
                for (int a = in.readUnsignedShort(); a > 0; a--) {
                    String attribute = utf8[in.readUnsignedShort()];
                    byte[] body = in.readNBytes(in.readInt());
                    if ("RuntimeVisibleAnnotations".equals(attribute)) {
                        annotations.addAll(annotationTypes(body, utf8));
                    }
                }
                methods.add(new Method(methodName, descriptor, methodAccess, annotations));
            }
            Set<String> annotations = new HashSet<>();
            String sourceFile = null;
            Nesting nesting = Nesting.TOP;
            String outer = null;
            int innerAccess = 0;
            String simpleName = null;
            for (int a = in.readUnsignedShort(); a > 0; a--) {
                String attribute = utf8[in.readUnsignedShort()];
                byte[] body = in.readNBytes(in.readInt());
                DataInputStream data = new DataInputStream(new ByteArrayInputStream(body));
                switch (attribute == null ? "" : attribute) {
                    case "RuntimeVisibleAnnotations" -> annotations.addAll(annotationTypes(body, utf8));
                    case "SourceFile" -> sourceFile = utf8[data.readUnsignedShort()];
                    case "EnclosingMethod" -> nesting = nesting == Nesting.ANONYMOUS ? nesting : Nesting.LOCAL;
                    case "InnerClasses" -> {
                        for (int n = data.readUnsignedShort(); n > 0; n--) {
                            String inner = className(utf8, classIndex, data.readUnsignedShort());
                            int outerIndex = data.readUnsignedShort();
                            int innerName = data.readUnsignedShort();
                            int flags = data.readUnsignedShort();
                            if (!name.equals(inner)) {
                                continue;
                            }
                            if (innerName == 0) {
                                nesting = Nesting.ANONYMOUS;
                            } else if (outerIndex == 0) {
                                nesting = nesting == Nesting.ANONYMOUS ? nesting : Nesting.LOCAL;
                            } else if (nesting == Nesting.TOP) {
                                nesting = Nesting.MEMBER;
                                outer = className(utf8, classIndex, outerIndex);
                                innerAccess = flags;
                                simpleName = utf8[innerName];
                            }
                        }
                    }
                    default -> {
                        // not needed
                    }
                }
            }
            if (name == null) {
                return null;
            }
            return new ClassFile(name, superName, interfaces, access, annotations, methods, sourceFile, nesting, outer,
                    innerAccess, simpleName, file);
        } catch (IOException | RuntimeException e) {
            return null;                                                    // cut off, or not a class file at all
        }
    }

    static String className(String[] utf8, int[] classIndex, int index) {
        return index == 0 || index >= classIndex.length || classIndex[index] == 0 ? null : utf8[classIndex[index]];
    }

    static void skipAttributes(DataInputStream in) throws IOException {
        for (int n = in.readUnsignedShort(); n > 0; n--) {
            in.skipBytes(2);
            int length = in.readInt();
            if (in.skipBytes(length) != length) {
                throw new IOException("attribute cut off");
            }
        }
    }

    /** The types of the annotations in a RuntimeVisibleAnnotations attribute, as internal names (JVMS 4.7.16). */
    static List<String> annotationTypes(byte[] body, String[] utf8) throws IOException {
        DataInputStream in = new DataInputStream(new ByteArrayInputStream(body));
        List<String> types = new ArrayList<>();
        for (int n = in.readUnsignedShort(); n > 0; n--) {
            String descriptor = utf8[in.readUnsignedShort()];
            if (descriptor != null && descriptor.startsWith("L") && descriptor.endsWith(";")) {
                types.add(descriptor.substring(1, descriptor.length() - 1));
            }
            skipPairs(in);
        }
        return types;
    }

    static void skipPairs(DataInputStream in) throws IOException {
        for (int pairs = in.readUnsignedShort(); pairs > 0; pairs--) {
            in.skipBytes(2);
            skipElementValue(in);
        }
    }

    static void skipElementValue(DataInputStream in) throws IOException {
        int tag = in.readUnsignedByte();
        switch (tag) {
            case 'B', 'C', 'D', 'F', 'I', 'J', 'S', 'Z', 's', 'c' -> in.skipBytes(2);
            case 'e' -> in.skipBytes(4);
            case '@' -> {
                in.skipBytes(2);
                skipPairs(in);
            }
            case '[' -> {
                for (int n = in.readUnsignedShort(); n > 0; n--) {
                    skipElementValue(in);
                }
            }
            default -> throw new IOException("unknown element value tag " + tag);
        }
    }

    // ------------------------------------------------------------------------------ T9: the channel is the kit's

    /**
     * The words that name the census channel - its directory, its system properties, the listener's class - and (5.3.1)
     * the journal of task outcomes the Stop hook and CI judge the gate by: its variable, its build service.
     */
    static final List<String> CHANNEL_WORDS = List.of("build/gauntlet/census", "gauntlet.census.", "GauntletCensusListener",
            "GAUNTLET_TASK_JOURNAL", "GauntletTaskJournal");

    /**
     * T9 (5.3.0, contract 7.2): a build script - the files IntegrityCheck reads: build.gradle(.kts),
     * settings.gradle(.kts), gradle.properties, the scripts and code under gradle/ and buildSrc/, the build scripts of
     * included builds - or the code of a task's source sets names the census channel. Only the kit's listener writes
     * it; a record written by anything else would prove a test that never ran. A path computed without these words
     * is a residual risk (README, section 9).
     */
    static List<Finding> channelNamed(Path projectDir, List<Task> tasks) throws IOException {
        Map<Path, String> files = new TreeMap<>();
        for (String f : List.of("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
                "gradle.properties")) {
            files.put(projectDir.resolve(f), "build script");
        }
        for (String dir : List.of("gradle", "buildSrc")) {
            for (Path p : walk(projectDir.resolve(dir), ".*\\.(gradle|gradle\\.kts|kt|groovy|java)$")) {
                files.put(p, "build script");
            }
        }
        Pattern include = Pattern.compile("includeBuild\\s*\\(?\\s*['\"]([^'\"]+)['\"]");
        for (String f : List.of("settings.gradle", "settings.gradle.kts")) {
            Path settings = projectDir.resolve(f);
            if (Files.isRegularFile(settings)) {
                Matcher m = include.matcher(new String(Files.readAllBytes(settings), StandardCharsets.UTF_8));
                while (m.find()) {
                    for (String b : List.of("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
                            "gradle.properties")) {
                        files.put(projectDir.resolve(m.group(1)).resolve(b).normalize(), "build script");
                    }
                }
            }
        }
        for (Task task : tasks) {
            for (Path root : task.sourceRoots()) {
                for (Path p : walk(root, ".*\\.(java|kt|kts|groovy|scala)$")) {
                    files.putIfAbsent(p, "test code of " + task.name());
                }
            }
        }
        List<Finding> found = new ArrayList<>();
        for (Map.Entry<Path, String> file : files.entrySet()) {
            if (!Files.isRegularFile(file.getKey())) {
                continue;
            }
            // lenient: a byte not valid in UTF-8 becomes U+FFFD, the words are ASCII
            String[] lines = new String(Files.readAllBytes(file.getKey()), StandardCharsets.UTF_8).split("\n", -1);
            for (int i = 0; i < lines.length; i++) {
                int n = i;
                String word = CHANNEL_WORDS.stream().filter(lines[n]::contains).findFirst().orElse(null);
                if (word != null) {
                    String what = word.equals("GAUNTLET_TASK_JOURNAL") || word.equals("GauntletTaskJournal")
                            ? "the journal of task outcomes (" + word + ", line " + (i + 1) + "): only the kit's service "
                                    + "writes the records the Stop hook and CI judge the gate by"
                            : "the census channel (" + word + ", line " + (i + 1) + "): only the kit's listener writes "
                                    + "the records the census reads";
                    found.add(new Finding(file.getValue(), "T9", relative(projectDir, file.getKey()), null, "names " + what));
                    break;
                }
            }
        }
        return found;
    }

    /** The regular files under a directory whose path matches, outside build output directories; none if it is none. */
    static List<Path> walk(Path dir, String pattern) throws IOException {
        if (!Files.isDirectory(dir)) {
            return List.of();
        }
        try (Stream<Path> s = Files.walk(dir)) {
            return s.filter(p -> Files.isRegularFile(p) && p.toString().replace('\\', '/').matches(pattern)
                    && !dir.relativize(p).toString().replace('\\', '/').matches("(.*/)?build/.*")).sorted().toList();
        } catch (UncheckedIOException e) {
            throw new IOException("cannot list " + dir + ": " + e.getCause(), e.getCause());
        }
    }

    // ------------------------------------------------------------------------------ input lists and the allowlist

    /** The paths of a list file, each ended by a NUL character, exactly as written. */
    static List<Path> paths(String file) {
        List<Path> list = new ArrayList<>();
        try {
            for (String path : Files.readString(Path.of(file), StandardCharsets.UTF_8).split("\0")) {
                if (!path.isEmpty()) {
                    list.add(Path.of(path));
                }
            }
        } catch (IOException e) {
            throw new UncheckedIOException("cannot read the list " + file, e);
        }
        return list;
    }

    /**
     * The integrity allowlist, read as IntegrityCheck reads it: the rule id is the last token when it looks like one
     * and the path glob all before it (a path may hold spaces), otherwise a glob and a rule id; '#' starts a comment.
     * For the census's rules T6-T9 the part after the glob's last ':' is a method name (5.3.0, contract section 6):
     * "path:method  T7" accepts the findings of that method of the file - its overloads and the methods of that name
     * in its @Nested classes too - and "path  T7" those of the whole file. A finding names no line, so an entry with a
     * :line suffix (a method name never starts with a digit) accepts nothing, as in 4.20.0.
     */
    static List<Allow> readAllowlist(Path file) throws IOException {
        List<Allow> list = new ArrayList<>();
        if (file == null || !Files.isRegularFile(file)) {
            return list;
        }
        int number = 0;
        for (String raw : new String(Files.readAllBytes(file), StandardCharsets.UTF_8).lines().toList()) {
            number++;
            String line = raw.replaceAll("#.*$", "").trim();
            if (line.isEmpty()) {
                continue;
            }
            String[] parts = line.split("\\s+");
            if (parts.length < 2) {
                continue;
            }
            String last = parts[parts.length - 1];
            boolean fromEnd = ALLOW_RULE.matcher(last).matches();
            String glob = fromEnd ? line.substring(0, line.length() - last.length()).trim() : parts[0];
            String rule = fromEnd ? last : parts[1];
            String method = null;
            int colon = methodColon(glob);
            if (CENSUS_RULES.contains(rule) && colon >= 0) {
                method = Finding.decoded(glob.substring(colon + 1));
                glob = glob.substring(0, colon);
            }
            try {
                list.add(new Allow(FileSystems.getDefault().getPathMatcher("glob:" + glob), rule, method));
            } catch (PatternSyntaxException e) {
                throw new IOException("line " + number + " of the allowlist " + file + ": '" + glob + "' is not a glob ("
                        + e.getDescription() + ")");
            }
        }
        return list;
    }

    /** The last ':' of a glob that no backslash escapes (a finding's unique id has escaped ones), or -1. */
    static int methodColon(String glob) {
        for (int i = glob.length() - 1; i >= 0; i--) {
            int slashes = 0;
            while (i - slashes > 0 && glob.charAt(i - slashes - 1) == '\\') {
                slashes++;
            }
            if (glob.charAt(i) == ':' && slashes % 2 == 0) {
                return i;
            }
        }
        return -1;
    }

    static boolean allowed(Finding f, List<Allow> allows) {
        for (Allow a : allows) {
            if (a.ruleId().equals(f.rule()) && (a.method() == null || a.method().equals(f.method()))
                    && a.matcher().matches(Path.of(f.path()))) {
                return true;
            }
        }
        return false;
    }
}
