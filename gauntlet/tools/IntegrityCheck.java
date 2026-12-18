import java.io.FileDescriptor;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.PrintStream;
import java.io.UncheckedIOException;
import java.nio.ByteBuffer;
import java.nio.CharBuffer;
import java.nio.charset.Charset;
import java.nio.charset.CharsetDecoder;
import java.nio.charset.CodingErrorAction;
import java.nio.charset.StandardCharsets;
import java.nio.file.FileSystems;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.PathMatcher;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.BitSet;
import java.util.Comparator;
import java.util.Deque;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.TreeSet;
import java.util.function.Predicate;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.stream.Stream;

/**
 * Integrity check: finds the usual ways to turn a red gauntlet green without fixing anything.
 *
 * <p>If nobody reads the code, the gates must not be quietly bypassable. This scans tests, production code, feature
 * files and build scripts for skip/suppress/exclude tricks. A finding can be accepted only by the human, in
 * gauntlet/config/integrity-allowlist.txt, a line {@code <path glob relative to the project root> <RULE-ID>  # reason}.
 * Usage: {@code java IntegrityCheck.java --root . [--features <dir>] [--allowlist <file>] [--encoding <charset>]
 * [--test-encoding <charset>] [--acceptance-encoding <charset>]}
 * --encoding is the charset of src/main/java (default UTF-8); src/test/java and src/acceptanceTest/java, compiled by
 * tasks of their own, take --test-encoding and --acceptance-encoding (default: --encoding). A Java source that is not
 * valid text in its charset is finding E1, never silence. Feature files, build scripts, properties and the allowlist
 * are read as UTF-8, and a byte that is not UTF-8 never stops the scan there.
 *
 * <p>Before a rule looks at a Java source or a build script the file is read as its compiler reads it ({@link Lexer}):
 * comments are no code, a brace in a string is no brace.
 * Exit codes: 0 = clean, 1 = findings, 2 = usage or IO error.
 */
public class IntegrityCheck {

    enum Kind { TEST, MAIN, FEATURE, BUILD, PROPS }

    /** Whose reading of a file the rules follow: javac's, Groovy's, Kotlin's - or plain lines with comment lines. */
    enum Lang {
        JAVA, GROOVY, KOTLIN, PROPERTIES, FEATURE;

        static Lang of(Path file) {
            String name = file.getFileName().toString();
            return name.endsWith(".java") ? JAVA
                    : name.endsWith(".kts") || name.endsWith(".kt") ? KOTLIN
                    : name.endsWith(".properties") ? PROPERTIES
                    : name.endsWith(".feature") ? FEATURE
                    : GROOVY;
        }
    }

    record Rule(String id, Kind kind, Pattern pattern, boolean includeComments, String why) {
    }

    record Finding(String path, int line, Rule rule, String text) {
    }

    record Allow(PathMatcher matcher, int line, String ruleId) {
    }

    /**
     * A block that configures a packaging/doc task. Inside each/forEach the task is only the
     * closure's argument; everywhere else it is also what a bare enabled = false addresses.
     */
    record Block(boolean each, String parameter, boolean ownParameters) {
    }

    /** 15.3: a block of several tasks; names null - all; tests - Test ones too. */
    record Chosen(int owner, Set<String> names, boolean tests) {
        boolean gate() { return names == null ? tests : names.stream().anyMatch(n -> GATE_TEST.matcher(n).matches()); }
    }

    /** Switching off packaging/doc tasks (e.g. Spring Boot's plain jar) is normal and not a gate. */
    static final String HARMLESS_NAMES = "(jar|bootJar|bootRun|javadoc\\w*|sourcesJar|distZip|distTar|startScripts"
            + "|bootDist\\w*|bootStartScripts|bootBuildImage|publish\\w*|generate\\w*|openApi\\w*|Jar|Javadoc|Zip|Tar)";
    static final Pattern HARMLESS_NAME = Pattern.compile("(?i)^(?:" + HARMLESS_NAMES + ")$");
    static final Pattern ALLOW_LINE_SUFFIX = Pattern.compile("^(.+):(\\d+)$");
    static final Pattern ALLOW_RULE = Pattern.compile("[A-Z]\\d+");
    static final String OFF = "\\b(is)?[eE]nabled\\s*=\\s*false|setEnabled\\s*\\(\\s*false"
            + "|(?<![\\w$])enabled(?:\\s+|\\s*\\(\\s*)false(?![\\w$])";
    static final Pattern DISABLED = Pattern.compile(OFF);
    /**
     * The end of a call chain that names tasks: named("x"), getByName<T>("x"), register("x", T) (groups 1, 3: type,
     * name) or withType<T>(), withType(T) (groups 4, 5). The name is a plain literal - "${x}jar" names nothing.
     */
    static final Pattern TASK_CALL = Pattern.compile("(?<![\\w$])(?:(?:named|getByName|findByName|register|create"
            + "|maybeCreate)(?:<(\\w+)>)?\\(([\"'])([^\"'$\\\\]*)\\2(?:,[^()]*)?\\)"
            + "|withType(?:<(\\w+)>(?:\\(\\))?|\\((\\w+)\\)))$");
    /** A task named by its accessor. In front of a block: jar or tasks.jar; as a receiver: any last name. */
    static final Pattern OWN_TASK = Pattern.compile("(?:^|(?<![\\w$])tasks\\.)([A-Za-z_$][\\w$]*)$");
    static final Pattern LAST_ID = Pattern.compile("(?:^|\\.)([A-Za-z_$][\\w$]*)$");
    /**
     * The include and exclude patterns of a Test task (test { exclude 'x' }). The same words mean other things for jar,
     * a copy, a source set, a dependency, so B2 reports them only in a gate Test task.
     */
    static final String TEST_PATTERNS = "(?<![\\w$])(?:exclude|include|excludes|includes|setExcludes|setIncludes)(?![\\w$])";
    static final Pattern TEST_PATTERN = Pattern.compile(TEST_PATTERNS);
    /** What writes the patterns behind includes/excludes: an assignment, <<, a changing call. */
    static final Pattern ASSIGNED = Pattern.compile("(?:[-+*/%&|^?]|<<|>>>?|\\*\\*)?=(?![=~])|<<");
    static final Pattern MUTATED = Pattern.compile("(?:\\?|!!)?\\.\\s*(?:add|addAll|clear|remove|removeAll|removeIf|retainAll"
            + "|leftShift|plusAssign|minusAssign|apply|also|run|let|with|tap)(?![\\w$])");
    /** Kotlin's with(...) around the patterns: with(excludes) { add("x") } changes them as well. */
    static final Pattern WITH_CALL = Pattern.compile("(?<![\\w$.])with\\s*$");
    /** The Test tasks the gauntlet runs, risk ones too (5.2.2); testTask - a JVM test suite's. */
    static final Pattern GATE_TEST = Pattern.compile(
            "test|archTest|acceptanceTest|gherkinMutantsRun|testTask|riskTest|riskAcceptanceTest|riskProbes");
    /** Test tasks by type: withType(Test), withType<Test>(), withType(Test::class.java), tasks.getting(Test::class). */
    static final Pattern TEST_TYPE = Pattern.compile("(?<![\\w$])(?:withType(?:<(?:[\\w$]+\\.)*Test>(?:\\(\\))?"
            + "|\\((?:[\\w$]+\\.)*Test(?:::class(?:\\.java)?|\\.class)?\\))"
            + "|(?:getting|existing)\\((?:[\\w$]+\\.)*Test::class(?:\\.java)?(?:,[^()]*)?\\))$");
    /** The task behind a provider: tasks.named("test").get(). */
    static final Pattern PROVIDED = Pattern.compile("(?:\\?|!!)?\\.get\\(\\)$");
    /**
     * Blocks whose bare calls still reach the Test task they sit in: test { filter { exclude 'x' } }, doFirst() { }
     * too; behind a receiver they configure the task it names: test.doFirst { }.
     */
    static final String TEST_INNERS = "(?:filter|useJUnitPlatform|useJUnit|useTestNG|options|doFirst|doLast)(?:\\(\\))?";
    static final Pattern TEST_INNER = Pattern.compile(TEST_INNERS);
    static final Pattern TEST_INNER_OF = Pattern.compile("(.+)\\." + TEST_INNERS);
    /** Control blocks run in the block around them: test { if (ci) { exclude 'x' } } configures test. */
    static final Pattern CONTROL = Pattern.compile(
            "(?:if|for|while|switch|catch|synchronized|when)\\(.*\\)|else|try|finally|do|when");
    /** A name in a condition: name, getName(), it.name (1 - the receiver); project.name, a.b.name are others. */
    static final Pattern NAME_CONDITION = Pattern.compile(
            "(?<![\\w$.])(?:([A-Za-z_$][\\w$]*)\\s*\\??\\.\\s*)?(?:name|getName\\(\\))(?![\\w$(])");
    /** 15.3: [t ->] [return] it.name == 'x' or 'x' == it.name - param 1, receiver 2 or 7, literal 4 or 6. */
    static final Pattern CANONICAL = Pattern.compile("\\s*(?:([\\w$]+)\\s*->)?\\s*(?:return\\s+)?(?:([\\w$]+)\\.name\\s*==\\s*"
            + "(['\"])(.*)\\3|(['\"])(.*)\\5\\s*==\\s*([\\w$]+)\\.name)\\s*;?\\s*", Pattern.DOTALL);
    /** 17.7, 18.2: a bare ==, literals masked: no -> and no word return. */
    static final Pattern IF = Pattern.compile("(?s)\\s*if\\s*\\(((?:(?!->|(?<![\\w$])return(?![\\w$])).)*)\\)\\s*");
    /** 15.3, 16.3: withType's whole argument, a type outside Test's (2; 1 - qualifier); others may hold Test. */
    static final Pattern NOT_TEST = Pattern.compile("(?<![\\w$])withType[<(]((?:[\\w$]+\\.)*)((?:Boot)?(?:Jar|War)|Zip|Tar"
            + "|Copy|Sync|Delete|ProcessResources|(?:Java|Groovy|Kotlin)Compile|Javadoc|(?:Java)?Exec|Checkstyle|Pmd"
            + "|JacocoReport|AbstractArchiveTask)(?:>|(?:\\.class|::class(?:\\.java)?)?[,)])");
    /** 17.6: withType(Test); on the top level it vetoes the exemption of NOT_TEST. */
    static final Pattern TEST_LINK = Pattern.compile("(?<![\\w$])withType[<(](?:[\\w$]+\\.)*Test(?:>|(?:\\.class"
            + "|::class(?:\\.java)?)?[,)])");
    static final String KNOWN = "org\\.(?:gradle|springframework\\.boot\\.gradle|jetbrains\\.kotlin\\.gradle)\\.";
    /** 16.3, 16.11, 16.12: a name the script imports as or from another package, declares or assigns. */
    static final Pattern ALIAS = Pattern.compile("(?m)(?:^\\s*import\\s+[\\w$.]+\\s+as\\s+|^\\s*import\\s+(?:static\\s+)?(?!"
            + KNOWN + ")(?:[\\w$]+\\.)+(?=[\\w$]+\\s*;?[ \\t]*$)|(?<![\\w$.])(?:(?:class"
            + "|typealias)\\s+|(?:def|var|val|final)\\s+(?:[\\w$.<>\\[\\]]+\\s+)?|(?=[\\w$]+\\s*=(?![=~]))))([\\w$]+)");
    /** The filters of Test alone (B2). */
    static final String TEST_FILTERS = "(?<![\\w$])(?:set)?(?:[Ee]xclude|[Ii]nclude)(?:TestsMatching|Test|Patterns|Tags"
            + "|Engines|Categories|Groups)(?![\\w$])|(?:set)?[Tt]estNameIncludePatterns|failOnNoDiscoveredTests";
    /** 16.12-16.14: only a Test task has them, whatever withType names. */
    static final Pattern TEST_API = Pattern.compile("(?<![\\w$])use(?:JUnitPlatform|JUnit|TestNG)(?![\\w$])|" + TEST_FILTERS);
    /** 17.2, 18.3: a skeleton whose every top-level link keeps the collection. */
    static final Pattern KEPT = Pattern.compile("(?:project\\.)?tasks(?:\\??\\.(?:matching|withType|named|getByName"
            + "|configure(?:Each)?|all|each|forEach|tap|also|apply)(?:<>)?(?:\\(\\))?(?:\\{})?)*");
    /** 16.3, 18.4, 19.1: withType(Test).named('x') with any type or none, a trailing comma too - a direct choice. */
    static final Pattern DIRECT = Pattern.compile("\\.(?:named|getByName)(?:<[^()]*>)?\\((['\"])([^'\"$\\\\]*)\\1"
            + "(?:,[^,()'\"]*)?,?\\)$");
    static final Pattern MATCHING = Pattern.compile("(?<![\\w$])matching\\s*\\{");
    static final Pattern SEVERAL_TASKS = Pattern.compile("^(?:project\\.)?tasks(?:\\??\\.(?:withType|configureEach|all"
            + "|each|forEach|matching)(?![\\w$])|$)");
    /** A loop variable or a catch parameter called name: for (name in [...]) declares a name, it tests none. */
    static final Pattern NAME_DECLARED = Pattern.compile("for\\s*\\(\\s*(?:[\\w$.<>\\[\\],?\\s]*\\s)?name\\s*(?::|in(?![\\w$]))"
            + "|catch\\s*\\(\\s*(?:[\\w$.|\\s]*\\s)?name\\s*\\)");
    /** A name with its arguments: x in suites { x(JvmTestSuite) { } } and in task x(type: Test) { }. */
    static final Pattern DECLARED = Pattern.compile("^([A-Za-z_$][\\w$]*)(?:\\(.*\\))?$");
    /** Kotlin's delegated task or suite, named by its val: val x by tasks.registering(Test::class). */
    static final Pattern DELEGATED = Pattern.compile("(?:^|(?<![\\w$])tasks\\.)(?:registering|creating|getting|existing)"
            + "(?:<[\\w$.]+>)?(?:\\([^()]*\\))?$");
    static final Pattern VAL_BY = Pattern.compile("(?<![\\w$])va[lr]\\s+([A-Za-z_$][\\w$]*)(?:\\s*:[^=\\n]*?)?\\s+by\\s*$");
    /** The JVM test suites (testing { suites { } }) and a suite on the way: testing.suites.x. */
    static final Pattern SUITES = Pattern.compile("(?:testing\\.)?suites");
    static final Pattern SUITE_PATH = Pattern.compile("(?<![\\w$])suites\\.(?:(?:named|getByName|findByName|getAt|register|create"
            + "|maybeCreate)(?:<[\\w$.]+>)?\\(([\"'])([^\"'$\\\\]*)\\1|([A-Za-z_$][\\w$]*)(?=[.{]|$))");
    /** Kotlin's delegate of a suite, named by its val: val x by testing.suites.registering(...). */
    static final Pattern SUITE_DELEGATE = Pattern.compile("(?<![\\w$])suites\\.(?:registering|creating|getting|existing)"
            + "(?:<[\\w$.]+>)?(?:\\([^()]*\\))?$");
    /** A block in suites { } that names its suite: test { }, x(JvmTestSuite) { }. */
    static final Pattern SUITE_BLOCK = Pattern.compile(
            "^([A-Za-z_$][\\w$]*)(?:\\((?:(?:[\\w$]+\\.)*JvmTestSuite(?:::class(?:\\.java)?|\\.class)?)?\\))?$");
    /**
     * Words of the suite container, not names of suites: every suite, an opaque choice of them, a lookup whose name is
     * an expression (named(unit), named { it == 'test' }).
     */
    static final Pattern EVERY_SUITE = Pattern.compile("configureEach|configure|all|each|forEach|withType|matching|findAll"
            + "|find|named|getByName|findByName|getAt|register|create|maybeCreate|registering|creating|getting|existing");
    /** The test selection names B2 reported before 4.3: still a finding wherever they stand. */
    static final Pattern SELECTION_ANYWHERE = Pattern.compile(
            "(?:exclude|include)TestsMatching|(?:exclude|include)Tags|excludeEngines|failOnNoDiscoveredTests");
    /** What a selection call may hang on and still configure its block's task: filter.includePatterns. */
    static final Pattern OWN_SELECTION = Pattern.compile("(?:(?:it|this|delegate)\\.)?(?:filter|options)|it|this|delegate");
    /** A task by its accessor on the container: tasks.smokeTest. */
    static final Pattern TASKS_ACCESSOR = Pattern.compile("(?<![\\w$])tasks\\.([A-Za-z_$][\\w$]*)$");
    /** A task the script declares: task x(type: Test) or task('x', type: Test). */
    static final Pattern TASK_KEYWORD = Pattern.compile("(?<![\\w$.])task\\s+$");
    static final Pattern DECLARED_CALL = Pattern.compile("(?<![\\w$.])task(?:<[\\w$.]+>)?\\(([\"'])([^\"'$\\\\]*)\\1[^()]*\\)$");
    /**
     * Where a script declares a task or a JVM test suite by name - what a bare x { } then names: task x(type: Test),
     * register('x', Test), val x by tasks.registering, x(JvmTestSuite).
     */
    static final Pattern DECLARATION = Pattern.compile("(?<![\\w$.])task\\s+([A-Za-z_$][\\w$]*)"
            + "|(?<![\\w$])(?:register|create|maybeCreate|task)(?:<[\\w$.]+>)?\\(\\s*([\"'])([A-Za-z_$][\\w$]*)\\2"
            + "|(?<![\\w$])va[lr]\\s+([A-Za-z_$][\\w$]*)[^=\\n]*?\\s+by\\s+(?:tasks\\.)?(?:registering|creating)"
            + "|(?<![\\w$.])([A-Za-z_$][\\w$]*)\\s*\\(\\s*JvmTestSuite\\s*\\)");
    static final Pattern NAME = Pattern.compile("[A-Za-z_$][\\w$]*");
    /** What may stand between the tasks and their block: tasks.withType(Jar).matching { }.configureEach { }. */
    static final Pattern CONFIGURER = Pattern.compile(
            "(?:(?:\\?|!!)?\\.matching\\{\\})*(?:(?:\\?|!!)?\\.(configure|configureEach|all|each|forEach)(?:\\(\\))?)?$");
    /** Single named parameter of a task-configuration closure: jar { t -> } / jar { Task t -> }. */
    static final Pattern CLOSURE_PARAM = Pattern.compile("^\\s*(?:final\\s+)?"
            + "(?:[\\p{javaJavaIdentifierStart}][\\p{javaJavaIdentifierPart}$.]*(?:\\s*<[^>]*>)?(?:\\[\\])?\\s+)?"
            + "([\\p{javaJavaIdentifierStart}][\\p{javaJavaIdentifierPart}$]*)\\s*->");
    /** A parameter list of its own, an empty one too ({ -> }): no implicit {@code it}. */
    static final Pattern CLOSURE_HEAD = Pattern.compile("^[\\w$.<>\\[\\]?,:()\\s]*->");

    /** An annotation as javac reads it: '@' and a simple or qualified name, with white space between. */
    static final String AT = "@\\s*(?:[\\w$]+\\s*\\.\\s*)*";

    static final List<Rule> RULES = List.of(
            rule("T1", Kind.TEST, AT + "Disabled\\w*", false, "disabled test"),
            rule("T2", Kind.TEST, AT + "Enabled(If|On)\\w*", false, "conditionally enabled test"),
            rule("T3", Kind.TEST, AT + "Ignore\\b", false, "ignored JUnit 4 test"),
            rule("T4", Kind.TEST, "\\bassum(e|ing)(True|False|That)\\s*\\(|\\bAssumptions\\.|(?<![.\\w])abort\\s*\\(", false,
                    "assumption can silently skip the test"),
            rule("T5", Kind.TEST, "disabledWithoutDocker\\s*=\\s*true", false,
                    "Testcontainers tests silently skipped without Docker"),
            rule("M1", Kind.MAIN, AT + "[\\w$]*(Generated(?!Value)|DoNotMutate|CoverageIgnore)\\w*", false,
                    "annotation hides code from coverage/CRAP/mutation"),
            rule("M2", Kind.MAIN, "CHECKSTYLE\\s*[:.]\\s*OFF|checkstyle:off|NOPMD|CPD-OFF", true,
                    "inline suppression of a quality check"),
            rule("M3", Kind.MAIN, AT + "SuppressWarnings\\s*\\(\\s*\\{?\\s*\"(checkstyle|PMD|CPD)", false,
                    "suppression of a quality check"),
            rule("F1", Kind.FEATURE,
                    "^\\s*(?:@\\S+\\s+)*@(ignore|ignored|disabled|skip|skipped|wip|pending|manual)(?![\\w-])", true,
                    "tag commonly used to exclude a scenario"),
            rule("B1", Kind.BUILD, "ignoreFailures|" + OFF + "|onlyIf\\s*[({]",
                    false, "build script switches a check off"),
            rule("B2", Kind.BUILD, TEST_FILTERS + "|" + TEST_PATTERNS, false, "build script filters which tests run"),
            rule("B3", Kind.BUILD, "maxSurviving|mutationThreshold|coverageThreshold|testStrengthThreshold"
                    + "|excludedClasses|excludedMethods|excludedTestClasses|excludedGroups|avoidCallsTo|targetClasses"
                    + "|targetTests|classDirectories|cucumber\\.(filter|features|glue)|junit\\.platform\\.execution\\.dryRun",
                    false, "build script reconfigures a gate (gates live in gauntlet/gauntlet.gradle)"),
            rule("B4", Kind.BUILD, "tasks\\s*\\.\\s*(named|getByName|register)\\s*(<[^>]*>)?\\s*\\(\\s*[\"'](gauntlet\\w*"
                    + "|crapGate|dryGate|integrityCheck|testCensus|archTest|acceptanceTest|acceptanceCheck|gherkin\\w+"
                    + "|mutationGate|pitest|pitSummary|jacocoTestReport|checkstyleGate|pmdGate|cpdReport"
                    + "|riskTest|riskAcceptanceTest|riskCoverage|riskCensus|riskProbeClasses|riskProbes)[\"']", false,
                    "build script touches a gauntlet task"),
            rule("B5", Kind.BUILD, "afterEvaluate|taskGraph|whenReady|beforeTask|projectsEvaluated", false,
                    "late build configuration can override the gauntlet"),
            // a dry run of the JUnit Platform runs no test, and the census counts a skipped test as run
            rule("P1", Kind.PROPS, "cucumber\\.(filter|features)|junit\\.platform\\.execution\\.dryRun", false,
                    "test properties filter scenarios or run no test (dry run)"));

    public static void main(String[] args) {
        System.exit(run(args, utf8(FileDescriptor.out), utf8(FileDescriptor.err)));
    }

    static PrintStream utf8(FileDescriptor fd) {
        return new PrintStream(new FileOutputStream(fd), true, StandardCharsets.UTF_8);
    }

    static int run(String[] args, PrintStream out, PrintStream err) {
        Path root = Path.of(".");
        Path features = null;
        Path allowlist = null;
        Path mainRootsFile = null;
        Path testRootsFile = null;
        Path acceptanceRootsFile = null;
        Path resourceRootsFile = null;
        Charset mainEncoding = StandardCharsets.UTF_8;
        Charset testEncoding = null;
        Charset acceptanceEncoding = null;
        try {
            for (int i = 0; i < args.length; i += 2) {
                switch (args[i]) {
                    case "--root" -> root = Path.of(args[i + 1]);
                    case "--features" -> features = Path.of(args[i + 1]);
                    case "--allowlist" -> allowlist = Path.of(args[i + 1]);
                    case "--main-roots-file" -> mainRootsFile = Path.of(args[i + 1]);
                    case "--test-roots-file" -> testRootsFile = Path.of(args[i + 1]);
                    case "--acceptance-roots-file" -> acceptanceRootsFile = Path.of(args[i + 1]);
                    case "--resource-roots-file" -> resourceRootsFile = Path.of(args[i + 1]);
                    case "--encoding" -> mainEncoding = Charset.forName(args[i + 1]);
                    case "--test-encoding" -> testEncoding = Charset.forName(args[i + 1]);
                    case "--acceptance-encoding" -> acceptanceEncoding = Charset.forName(args[i + 1]);
                    default -> throw new IllegalArgumentException("unknown option " + args[i]);
                }
            }
        } catch (RuntimeException e) {
            err.println("IntegrityCheck: " + e.getMessage());
            return 2;
        }
        root = root.toAbsolutePath().normalize();
        if (features == null) {
            features = root.resolve("src/acceptanceTest/resources/features");
        } else if (!features.isAbsolute()) {
            features = root.resolve(features);
        }
        try {
            List<Allow> allows = readAllowlist(allowlist == null ? null : root.resolve(allowlist));
            List<Finding> findings = new ArrayList<>();
            Set<Path> scanned = new HashSet<>();
            List<Path> testRoots = testRootsFile != null ? readRootList(testRootsFile, root)
                    : List.of(root.resolve("src/test/java"));
            List<Path> acceptanceRoots = acceptanceRootsFile != null ? readRootList(acceptanceRootsFile, root)
                    : List.of(root.resolve("src/acceptanceTest/java"));
            List<Path> mainRoots = mainRootsFile != null ? readRootList(mainRootsFile, root)
                    : List.of(root.resolve("src/main/java"));
            List<Path> resourceRoots = resourceRootsFile != null ? readRootList(resourceRootsFile, root)
                    : List.of(root.resolve("src/main/resources"), root.resolve("src/test/resources"),
                            root.resolve("src/acceptanceTest/resources"));
            for (Path dir : testRoots) {
                scanTree(root, dir, Kind.TEST, testEncoding == null ? mainEncoding : testEncoding, scanned, findings);
            }
            for (Path dir : acceptanceRoots) {
                scanTree(root, dir, Kind.TEST, acceptanceEncoding == null ? mainEncoding : acceptanceEncoding, scanned, findings);
            }
            for (Path dir : mainRoots) {
                scanTree(root, dir, Kind.MAIN, mainEncoding, scanned, findings);
            }
            scanTree(root, features, Kind.FEATURE, StandardCharsets.UTF_8, scanned, findings);
            for (String f : List.of("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
                    "gradle.properties")) {
                scanFile(root, root.resolve(f), Kind.BUILD, StandardCharsets.UTF_8, scanned, findings);
            }
            for (Path script : buildLogic(root)) {
                scanFile(root, script, Kind.BUILD, StandardCharsets.UTF_8, scanned, findings);
            }
            for (Path script : includedBuilds(root)) {
                scanFile(root, script, Kind.BUILD, StandardCharsets.UTF_8, scanned, findings);
            }
            for (Path dir : resourceRoots) {
                for (String f : List.of("junit-platform.properties", "cucumber.properties")) {
                    scanFile(root, dir.resolve(f), Kind.PROPS, StandardCharsets.UTF_8, scanned, findings);
                }
            }
            List<Finding> reported = findings.stream().filter(f -> !allowed(f, allows)).toList();
            List<String> structural = structuralProblems(root);
            return print(reported, findings.size() - reported.size(), structural, out);
        } catch (IOException e) {
            err.println("IntegrityCheck: " + e.getMessage());
            return 2;
        }
    }

    static List<Path> readRootList(Path listFile, Path root) throws IOException {
        List<Path> paths = new ArrayList<>();
        String content = new String(bytes(listFile), StandardCharsets.UTF_8);
        for (String entry : content.split("\0")) {
            if (!entry.isEmpty()) {
                Path p = Path.of(entry);
                paths.add((p.isAbsolute() ? p : root.resolve(p)).normalize());
            }
        }
        return paths;
    }

    /** Other places build logic can hide: extra script plugins under gradle/ and buildSrc/. */
    static List<Path> buildLogic(Path root) throws IOException {
        List<Path> scripts = new ArrayList<>();
        Path gauntlet = root.resolve("gauntlet/gauntlet.gradle");
        for (String dir : List.of("gradle", "buildSrc")) {
            Path d = root.resolve(dir);
            if (Files.isDirectory(d)) {
                scripts.addAll(files(d, p -> Files.isRegularFile(p) && !p.equals(gauntlet) && !p.toString().contains("/build/")
                        && p.toString().matches(".*\\.(gradle|gradle\\.kts|kt|groovy|java)$")));
            }
        }
        return scripts;
    }

    /** Build scripts of included builds: they run inside this build too, so the same rules scan them. */
    static List<Path> includedBuilds(Path root) throws IOException {
        List<Path> scripts = new ArrayList<>();
        Pattern include = Pattern.compile("includeBuild\\s*\\(?\\s*['\"]([^'\"]+)['\"]");
        for (String f : List.of("settings.gradle", "settings.gradle.kts")) {
            Path settings = root.resolve(f);
            if (!Files.isRegularFile(settings)) {
                continue;
            }
            Matcher m = include.matcher(read(settings, StandardCharsets.UTF_8));
            while (m.find()) {
                Path dir = root.resolve(m.group(1)).normalize();
                for (String b : List.of("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
                        "gradle.properties")) {
                    Path p = dir.resolve(b);
                    if (Files.isRegularFile(p)) {
                        scripts.add(p);
                    }
                }
            }
        }
        return scripts;
    }

    static List<String> structuralProblems(Path root) throws IOException {
        List<String> problems = new ArrayList<>();
        boolean applied = false;
        for (String f : List.of("build.gradle", "build.gradle.kts")) {
            Path p = root.resolve(f);
            if (Files.isRegularFile(p) && read(p, StandardCharsets.UTF_8).contains("gauntlet.gradle")) {
                applied = true;
            }
        }
        if (!applied) {
            problems.add("INTEGRITY build script does not apply gauntlet/gauntlet.gradle");
        }
        return problems;
    }

    static int print(List<Finding> findings, int allowedCount, List<String> structural, PrintStream out) {
        for (Finding f : findings) {
            out.println("INTEGRITY " + f.rule().id() + " " + f.path() + ":" + f.line() + "  " + f.rule().why()
                    + "  |  " + abbreviate(f.text().trim()));
        }
        structural.forEach(out::println);
        int total = findings.size() + structural.size();
        if (total == 0) {
            out.println("Integrity check: OK" + (allowedCount > 0 ? " (" + allowedCount + " allowlisted)" : ""));
            return 0;
        }
        out.println("Integrity check: FAILED - " + total + " finding(s). Fix the cause instead of hiding it.");
        out.println("  Only the human can accept a finding, in gauntlet/config/integrity-allowlist.txt (path-glob RULE-ID).");
        return 1;
    }

    static void scanTree(Path root, Path dir, Kind kind, Charset encoding, Set<Path> scanned, List<Finding> findings)
            throws IOException {
        if (!Files.isDirectory(dir)) {
            return;
        }
        String ext = kind == Kind.FEATURE ? ".feature" : ".java";
        for (Path p : files(dir, p -> p.toString().endsWith(ext))) {
            scanFile(root, p, kind, encoding, scanned, findings);
        }
    }

    static List<Path> files(Path dir, Predicate<Path> wanted) throws IOException {
        try (Stream<Path> s = Files.walk(dir)) {
            return s.filter(wanted).sorted().toList();
        } catch (IOException | UncheckedIOException e) {
            throw new IOException("cannot list " + dir + ": " + e, e);
        }
    }

    static void scanFile(Path root, Path file, Kind kind, Charset encoding, Set<Path> scanned, List<Finding> findings)
            throws IOException {
        if (!Files.isRegularFile(file)) {
            return;
        }
        Path norm = file.toAbsolutePath().normalize();
        if (!scanned.add(norm)) {
            return;
        }
        String rel = root.relativize(norm).toString().replace('\\', '/');
        byte[] bytes = bytes(file);
        // lenient: a byte not valid in the charset becomes U+FFFD, the scan goes on
        String content = new String(bytes, encoding);
        if (kind == Kind.TEST || kind == Kind.MAIN) {
            unreadable(rel, kind, bytes, encoding, content, findings);
        }
        new Source(rel, Lang.of(file), content).scan(kind, findings);
    }

    /**
     * A Java source the rules cannot read is finding E1: text not valid in javac's charset is other text to javac - a
     * UTF-16 test read as UTF-8 matches no rule; a charset decoding any byte gives U+0000, skipped in names.
     */
    static void unreadable(String rel, Kind kind, byte[] bytes, Charset encoding, String content, List<Finding> findings) {
        int line = undecodableLine(bytes, encoding);
        String why = "source is not valid " + encoding + ", so no rule can read it";
        if (line == 0 && content.indexOf('\0') >= 0) {
            line = (int) content.substring(0, content.indexOf('\0') + 1).lines().count();
            why = "source contains U+0000 (another charset, or a character hidden in a name), so no rule can read it";
        }
        if (line > 0) {
            findings.add(new Finding(rel, line, new Rule("E1", kind, null, false, why),
                    "give the gauntlet the charset javac reads this source with: options.encoding of its JavaCompile task"));
        }
    }

    /** The line of the first byte sequence that is not text in the charset; 0 when the whole file is. */
    static int undecodableLine(byte[] bytes, Charset encoding) {
        CharsetDecoder decoder = encoding.newDecoder().onMalformedInput(CodingErrorAction.REPORT)
                .onUnmappableCharacter(CodingErrorAction.REPORT);
        CharBuffer decoded = CharBuffer.allocate((int) (bytes.length * (double) decoder.maxCharsPerByte()) + 1);
        if (!decoder.decode(ByteBuffer.wrap(bytes), decoded, true).isError()) {
            return 0;
        }
        return (int) (decoded.flip() + "?").lines().count();
    }

    static byte[] bytes(Path file) throws IOException {
        try {
            return Files.readAllBytes(file);
        } catch (IOException e) {
            throw new IOException("cannot read " + file + ": " + e, e);
        }
    }

    /** Build scripts, settings and the allowlist: no javac decides their charset; a stray byte is no error. */
    static String read(Path file, Charset encoding) throws IOException {
        return new String(bytes(file), encoding);
    }

    /**
     * A file as the rules see it: {@code text} as its compiler reads it, {@code code} the same with every comment
     * blanked, {@code literal} the characters of its literals. Both keep the lines: an offset is a place in a line.
     */
    static final class Source {
        final String path;
        final Lang lang;
        final List<String> lines;
        final int[] lineStart;
        final String text;
        final String code;
        final BitSet literal;
        Set<String> declared;
        final Set<String> aliases = new HashSet<>();
        int[] innermost;

        Source(String path, Lang lang, String content) {
            this.path = path;
            this.lang = lang;
            this.lines = content.lines().toList();
            this.lineStart = new int[lines.size()];
            StringBuilder read = new StringBuilder(content.length() + 1);
            for (int i = 0; i < lines.size(); i++) {
                lineStart[i] = read.length();
                read.append(lang == Lang.JAVA ? asJavacReads(lines.get(i)) : lines.get(i)).append('\n');
            }
            this.text = read.toString();
            Lexer lexer = new Lexer(lang, text);
            this.code = new String(lexer.code);
            this.literal = lexer.literal;
            ALIAS.matcher(code).results().filter(a -> !literal.get(a.start(1))).forEach(a -> aliases.add(a.group(1)));
        }

        /**
         * A rule is searched in the whole source (a statement or an annotation may span lines), in a feature or
         * properties file line by line; one finding per rule and line, in line order.
         */
        void scan(Kind kind, List<Finding> findings) {
            List<Finding> found = new ArrayList<>();
            boolean byLine = lang == Lang.PROPERTIES || lang == Lang.FEATURE;
            for (Rule r : RULES) {
                if (r.kind() != kind) {
                    continue;
                }
                Matcher m = r.pattern().matcher(r.includeComments() ? text : code);
                int reported = -1;
                for (int region = 0; region < (byLine ? lines.size() : 1); region++) {
                    if (byLine) {
                        m.region(lineStart[region], lineStart[region] + lines.get(region).length());
                    }
                    while (m.find()) {
                        int line = lineOf(m.start());
                        if (line != reported && fires(r, kind, m)) {
                            found.add(new Finding(path, line + 1, r, lines.get(line)));
                            reported = line;
                        }
                    }
                }
            }
            found.sort(Comparator.comparingInt(Finding::line));
            findings.addAll(found);
        }

        boolean fires(Rule r, Kind kind, Matcher m) {
            if (kind != Kind.BUILD) {
                return r.includeComments() || !literal.get(m.start()); // "@Disabled" in a string is no annotation
            }
            if (r.id().equals("B2") && TEST_PATTERN.matcher(m.group()).matches()) {
                return filtersGateTests(m.start(), m.end());
            }
            if (r.id().equals("B2") && !SELECTION_ANYWHERE.matcher(m.group()).matches()) {
                return !selectsOtherTests(m.start()); // includeEngines in tasks.register('smokeTest', Test) { }
            }
            // only enabled = false of a packaging/doc task is exempt, never ignoreFailures or onlyIf
            return !(r.id().equals("B1") && DISABLED.matcher(m.group()).matches() && switchesOffOwnTask(m.start()));
        }

        /**
         * True when the exclude or include at {@code at} narrows the classes of a gate Test task: bare in a block
         * configuring such tasks or on one (test.exclude, it.exclude, test."exclude"(...)), written, not only read; not
         * jar { exclude }, a named argument, exclude group:, sourceSets.main.java.exclude, jacoco excludes, a string.
         */
        boolean filtersGateTests(int at, int end) {
            boolean property = code.startsWith("excludes", at) || code.startsWith("includes", at);
            boolean quoted = literal.get(at);
            if (quoted) { // Groovy calls a method by a string: test."exclude"('x')
                char quote = at > 0 ? code.charAt(at - 1) : ' ';
                if ("\"'`".indexOf(quote) < 0 || end >= code.length() || code.charAt(end) != quote
                        || at > 1 && literal.get(at - 2)) {
                    return false;
                }
                at--;
                end++;
            }
            int after = end;
            while (after < code.length() && (code.charAt(after) == ' ' || code.charAt(after) == '\t')) {
                after++;
            }
            if (after < code.length() && code.charAt(after) == ':' && !code.startsWith("::", after) && !literal.get(after)) {
                return false; // a named argument: fileTree(dir: d, include: '*.jar')
            }
            Block block = testBlock(enclosingBrace(at));
            int dot = back(at, true);
            char before = dot == 0 || literal.get(dot - 1) ? ' ' : code.charAt(dot - 1);
            if (property && !written(before == '[' && quoted ? behindBracket(end) : end) && !inWith(at)) {
                return false; // read for a log line or a copy: no filter
            }
            if (before != '.' && !(before == '[' && quoted)) {
                // a bare call configures the block's task; test.&exclude and Test::exclude only name the method
                return "@&:".indexOf(before) < 0 && block != null && !block.each() && !quoted;
            }
            int receiverEnd = back(dot - 1, true);
            if (before == '.' && receiverEnd > 0 && "?*".indexOf(code.charAt(receiverEnd - 1)) >= 0) {
                receiverEnd--; // tasks.findByName("test")?.exclude, tasks.withType(Test)*.exclude
            } else if (before == '.' && receiverEnd > 1 && code.startsWith("!!", receiverEnd - 2)) {
                receiverEnd -= 2;
            }
            String receiver = chain(chainStart(receiverEnd), receiverEnd);
            if (block != null) {
                if (receiver.equals(block.parameter())) {
                    return true;
                }
                if (receiver.equals("it")) { // as for B1: in Kotlin "it" there is an outer lambda's
                    return !block.ownParameters() && (lang != Lang.KOTLIN || block.each());
                }
                if (receiver.equals("this") || receiver.equals("delegate") && lang != Lang.KOTLIN) {
                    return !block.each();
                }
            }
            return namesGateTest(receiver, LAST_ID) && !otherSuiteTask(receiver, enclosingBrace(receiverEnd));
        }

        /**
         * True when the property that ends at {@code k} is written, not only read: assigned, added to ({@code <<}) or
         * changed by a call (ASSIGNED, MUTATED); Groovy also from the next line.
         */
        boolean written(int k) {
            k = skipBlanks(k);
            return k < code.length() && !literal.get(k) && (ASSIGNED.matcher(code).region(k, code.length()).lookingAt()
                    || MUTATED.matcher(code).region(k, code.length()).lookingAt());
        }

        /**
         * The first offset from {@code k} on that is no white space (a blanked comment is, and a Groovy backslash
         * ending a line).
         */
        int skipBlanks(int k) {
            while (k < code.length() && !literal.get(k) && (Character.isWhitespace(code.charAt(k))
                    || code.charAt(k) == '\\' && k + 1 < code.length() && code.charAt(k + 1) == '\n')) {
                k++;
            }
            return k;
        }

        /** True when the patterns at {@code at} are the argument of Kotlin's with: with(test.excludes) { }. */
        boolean inWith(int at) {
            int start = at;
            int dot = back(at, true);
            if (dot > 0 && code.charAt(dot - 1) == '.' && !literal.get(dot - 1)) {
                start = chainStart(back(dot - 1, true)); // with(test.excludes): the receiver starts the argument
            }
            int open = back(start, true);
            return open > 0 && code.charAt(open - 1) == '(' && !literal.get(open - 1)
                    && WITH_CALL.matcher(code.substring(Math.max(0, open - 41), open - 1)).find();
        }

        /** The offset behind the ']' that closes a subscript whose key ends at {@code k}: test['excludes']. */
        int behindBracket(int k) {
            k = skipBlanks(k); // a line break inside [ ] is no token: test['excludes'\n]
            return k < code.length() && code.charAt(k) == ']' && !literal.get(k) ? k + 1 : k;
        }

        /**
         * The block a brace opens, when it configures Test tasks the gauntlet runs; -1 is no brace. Inner blocks whose
         * bare calls reach the task (filter, doFirst) are looked through, no others.
         */
        Block testBlock(int brace) {
            Chosen chosen = chosen(brace);
            if (chosen != null) {
                return chosen.gate() ? block(chosen.owner(), chain -> true) : null;
            }
            int owner = ownBrace(brace);
            return owner < 0 ? null : block(owner, chain -> namesGateTest(chain, OWN_TASK) && !namesOtherTest(chain, owner)
                    || innerOfGateTest(chain, owner));
        }

        /** True when the chain is an inner block behind a receiver that names a gate task: test.doFirst. */
        boolean innerOfGateTest(String chain, int brace) {
            Matcher inner = TEST_INNER_OF.matcher(chain);
            return inner.matches() && namesGateTest(inner.group(1), LAST_ID) && !otherSuiteTask(inner.group(1), brace);
        }

        /**
         * True when the test selection at {@code at} (includeEngines, a filter pattern) is in a Test task the gauntlet
         * does not run, as namesOtherTest names it; anything else is a finding.
         */
        boolean selectsOtherTests(int at) {
            int name = at;
            if (literal.get(at) && at > 0 && !literal.get(at - 1) && "\"'`".indexOf(code.charAt(at - 1)) >= 0) {
                name = at - 1; // test.filter."includePatterns": the receiver decides
            }
            int dot = back(name, true);
            if (dot > 0 && !literal.get(dot - 1) && (code.charAt(dot - 1) == '.' || code.charAt(dot - 1) == '[')) {
                int end = back(dot - 1, true);
                if (!OWN_SELECTION.matcher(chain(chainStart(end), end)).matches()) {
                    return false; // smokeTest.filter.includePatterns: not a block of its own
                }
            }
            Chosen chosen = chosen(enclosingBrace(at));
            if (chosen != null) { // 16.17: a type outside Test frees no filter of Test alone
                return chosen.names() != null && !chosen.gate();
            }
            int owner = ownBrace(enclosingBrace(at));
            return owner >= 0 && block(owner, chain -> namesOtherTest(chain, owner)) != null;
        }

        /**
         * The block a call in the block at {@code brace} configures: inner blocks (filter) and control blocks
         * (if (ci) { }, else) are looked through, up to a condition that selectsTask, which is not.
         */
        int ownBrace(int brace) {
            List<Integer> controls = new ArrayList<>();
            int owner = outward(brace, controls);
            Block several = controls.isEmpty() || owner < 0 ? null : block(owner, Source::severalTests);
            for (int control : controls) {
                if (several != null && selectsTask(control, several)) {
                    return control;
                }
            }
            return owner;
        }

        /**
         * True when the condition at {@code control} names the testTask of suites' block {@code several} a statement
         * configures: bare, behind the parameter, delegate, Groovy's it, Kotlin's this; not Groovy's this,
         * project.name, a string, a loop/catch name.
         */
        boolean selectsTask(int control, Block several) {
            int start = chainStart(control);
            // as written: chain() drops the blanks of "name in [...]"
            if (NAME_DECLARED.matcher(code).region(start, control).lookingAt()) {
                return false;
            }
            String self = lang == Lang.KOTLIN ? "this" : "delegate";
            Matcher name = NAME_CONDITION.matcher(code).region(start, control);
            while (name.find()) {
                String receiver = name.group(1);
                if (!literal.get(name.start()) && (receiver == null || receiver.equals("it") && lang != Lang.KOTLIN
                        && !several.ownParameters() || receiver.equals(self) || receiver.equals(several.parameter()))) {
                    return true;
                }
            }
            return false;
        }

        /**
         * 15.3: a block of SEVERAL_TASKS names a task only by a whole matching { } predicate or, not in Kotlin, a body
         * of one if without else (CANONICAL), or DIRECT; else all, Test ones unless NOT_TEST.
         */
        Chosen chosen(int brace) {
            List<Integer> controls = new ArrayList<>();
            int owner = outward(brace, controls);
            String chain = owner < 0 ? "" : chain(chainStart(owner), owner);
            if (owner < 0 || !SEVERAL_TASKS.matcher(chain).find()) {
                return null;
            }
            List<String> found = new ArrayList<>();
            Matcher m = MATCHING.matcher(code);
            // 16.3, 16.15: matching in a predicate or in another link's block or argument chooses nothing
            int from = chainStart(owner);
            String bare = bare(from, owner), flat = bare.replaceAll("\\s", ""); // 17.5: no blank, as in chain()
            boolean kept = KEPT.matcher(skeleton(flat)).matches(); // 17.2, 18.3: no narrowing or freeing else
            for (int at = from; kept && at < owner && m.region(at, owner).find(); at = closing(m.end() - 1) + 1) {
                found.add(literal.get(m.start()) || opens(bare.substring(0, m.start() - from)) ? null
                        : canonical(code.substring(m.end(), closing(m.end() - 1)), null));
            }
            int c = controls.isEmpty() ? -1 : controls.get(controls.size() - 1);
            int k = c < 0 ? 0 : chainStart(c);
            Matcher condition = IF.matcher(c < 0 ? "" : bare(k, c));
            if (lang != Lang.KOTLIN && condition.matches()
                    && code.substring(owner + 1, k).matches("\\s*(?:[\\w$.<>\\[\\]?,:()\\s]*->)?\\s*")
                    && code.substring(closing(c) + 1, closing(owner)).isBlank()) {
                found.add(canonical(code.substring(k + condition.start(1), k + condition.end(1)), parameterOf(owner)));
            }
            Set<String> names = new TreeSet<>(found.stream().filter(n -> n != null).toList());
            Matcher how = CONFIGURER.matcher(chain);
            String head = how.find() ? chain.substring(0, how.start()) : chain;
            DIRECT.matcher(kept ? head : "").results().forEach(d -> names.add(d.group(2)));
            boolean tests = !kept || TEST_API.matcher(bare(owner, closing(owner))).find() || !NOT_TEST.matcher(flat)
                    .results().anyMatch(t -> !opens(flat.substring(0, t.start())) && (t.group(1).isEmpty()
                    ? !aliases.contains(t.group(2)) : t.group(1).matches(KNOWN + ".*")))
                    || TEST_LINK.matcher(flat).results().anyMatch(t -> !opens(flat.substring(0, t.start())));
            return new Chosen(owner, names.isEmpty() ? null : names, tests);
        }

        /** The task a canonical condition names (t.name for the parameter t, else it.name), or null. */
        static String canonical(String text, String parameter) {
            Matcher m = CANONICAL.matcher(text);
            boolean first = m.matches() && m.group(2) != null;
            String own = !m.matches() ? "" : m.group(1) != null ? m.group(1) : parameter != null ? parameter : "it";
            String name = m.matches() ? m.group(first ? 4 : 6) : null, quote = m.matches() ? m.group(first ? 3 : 5) : "";
            return name != null && own.equals(m.group(first ? 2 : 7)) && !name.contains(quote) && !name.contains("\\")
                    && !(quote.equals("\"") && name.contains("$")) ? name : null;
        }

        /** 17.1: the code from from to to, a literal's characters '_': no bracket or name in a string counts. */
        String bare(int from, int to) {
            char[] c = code.substring(from, to).toCharArray();
            literal.get(from, to).stream().forEach(k -> c[k] = '_');
            return new String(c);
        }

        /** 18.3: the chain's top level, each ( ), [ ], { } and a type argument behind a name emptied: a<>(){}. */
        static String skeleton(String s) {
            for (String was = ""; !s.equals(was); ) {
                was = s;
                s = s.replaceAll("([(\\[{])(?:[^(){}\\[\\]]|\\(\\)|\\[]|\\{})*([)\\]}])", "$1$2")
                        .replaceAll("(?U)(?<=[\\w$])<(?:[^<>(){}\\[\\]]|<>)*>", "<>"); // 19.3: Unicode
            }
            return s;
        }

        /** 16.15, 16.16, 19.2: a bracket left open - ( [ { or, outside them, the < of a type argument. */
        static boolean opens(String s) {
            int depth = 0, angle = 0;
            for (char c : s.toCharArray()) {
                depth += "([{".indexOf(c) >= 0 ? 1 : ")]}".indexOf(c) >= 0 ? -1 : 0;
                angle += depth != 0 ? 0 : c == '<' ? 1 : c == '>' ? -1 : 0;
            }
            return (depth | angle) != 0;
        }

        /** The '}' that closes the brace at {@code open}; a brace in a string is no brace. */
        int closing(int open) {
            int depth = 0;
            for (int k = open; k < code.length(); k++) {
                char c = literal.get(k) ? ' ' : code.charAt(k);
                depth += c == '{' ? 1 : c == '}' ? -1 : 0;
                if (depth == 0) {
                    return k;
                }
            }
            return code.length();
        }

        /** Out past controls (collected) and inner blocks. */
        int outward(int brace, List<Integer> controls) {
            int owner = brace;
            for (; owner >= 0; owner = enclosingBrace(owner)) {
                String chain = chain(chainStart(owner), owner);
                if (CONTROL.matcher(chain).matches()) {
                    controls.add(owner);
                } else if (!TEST_INNER.matcher(chain).matches()) {
                    break;
                }
            }
            return owner;
        }

        /** One parameter; "->" for none or several ({ -> }); null for no list. */
        String parameterOf(int brace) {
            Matcher parameter = CLOSURE_PARAM.matcher(code).region(brace + 1, code.length());
            return parameter.lookingAt() && isCode(brace + 1, parameter.end()) ? parameter.group(1)
                    : CLOSURE_HEAD.matcher(code).region(brace + 1, code.length()).lookingAt() ? "->" : null;
        }

        /** True when the chain names several Test tasks: tasks.withType(Test) or the testTask of suites. */
        static boolean severalTests(String chain) {
            chain = PROVIDED.matcher(chain).replaceFirst("");
            Matcher type = TEST_TYPE.matcher(chain);
            Matcher last = LAST_ID.matcher(chain);
            return type.find() && chain.startsWith("withType", type.start())
                    || last.find() && last.group(1).equals("testTask");
        }

        /**
         * True when the chain in front of the block at {@code brace} names one Test task the gauntlet does not run:
         * register('x', Test), named('x'), tasks.x, task x(type: Test) or task('x', type: Test), val x by
         * tasks.registering(Test::class), a task or suite the script declares, a suite's testTask other than test's.
         */
        boolean namesOtherTest(String chain, int brace) {
            int start = chainStart(brace);
            String ahead = code.substring(Math.max(0, start - 200), start);
            Matcher call = TASK_CALL.matcher(chain);
            Matcher declared = DECLARED.matcher(chain);
            Matcher declaredCall = DECLARED_CALL.matcher(chain);
            Matcher accessor = TASKS_ACCESSOR.matcher(chain);
            String name;
            if (chain.equals("testTask")) {
                return otherSuite(brace);
            } else if (call.find()) {
                name = call.group(3); // null: withType(T) names no one task
            } else if (TASK_KEYWORD.matcher(ahead).find() && declared.matches()) {
                name = declared.group(1);
            } else if (declaredCall.find()) {
                name = declaredCall.group(2);
            } else if (DELEGATED.matcher(chain).find()) {
                Matcher val = VAL_BY.matcher(ahead);
                name = val.find() ? val.group(1) : null;
            } else if (accessor.find()) {
                name = accessor.group(1);
            } else if (NAME.matcher(chain).matches() && declared().contains(chain)) {
                name = chain; // smokeTest { }: a task this script declares
            } else {
                return false;
            }
            return name != null && !GATE_TEST.matcher(name).matches();
        }

        /** The tasks and JVM test suites this script declares by name. */
        Set<String> declared() {
            if (declared == null) {
                declared = new HashSet<>();
                Matcher m = DECLARATION.matcher(code);
                while (m.find()) {
                    for (int group : new int[] {1, 3, 4, 5}) {
                        if (m.group(group) != null && !literal.get(m.start())) {
                            declared.add(m.group(group));
                        }
                    }
                }
            }
            return declared;
        }

        /** True when the chain is the testTask of a JVM test suite (or its task) and that suite is not test. */
        boolean otherSuiteTask(String chain, int brace) {
            Matcher name = LAST_ID.matcher(PROVIDED.matcher(chain).replaceFirst(""));
            return name.find() && name.group(1).equals("testTask") && otherSuite(brace);
        }

        /**
         * True when the block at {@code brace} sits in a JVM test suite other than test, named as such: x(JvmTestSuite)
         * { }, suites.named('x'), val x by registering(JvmTestSuite::class); not every suite, not an unknown one.
         */
        boolean otherSuite(int brace) {
            for (int b = brace; b >= 0; b = enclosingBrace(b)) {
                String chain = chain(chainStart(b), b);
                Matcher path = SUITE_PATH.matcher(chain);
                if (path.find()) {
                    return isOtherSuite(path.group(2) != null ? path.group(2) : path.group(3));
                }
                if (SUITE_DELEGATE.matcher(chain).find()) {
                    return isOtherSuite(valName(b));
                }
                int outer = enclosingBrace(b);
                while (outer >= 0 && CONTROL.matcher(chain(chainStart(outer), outer)).matches()) {
                    outer = enclosingBrace(outer); // suites { if (all) { test { } } }: test is still the child
                }
                if (outer >= 0 && SUITES.matcher(chain(chainStart(outer), outer)).matches()) {
                    return isOtherSuite(suiteName(chain, b));
                }
            }
            return false;
        }

        /**
         * The name a block in suites { } gives its suite - test, x(JvmTestSuite), register('x'), val x by
         * registering(JvmTestSuite::class) - or null for none (named(unit), if (x)).
         */
        String suiteName(String chain, int brace) {
            Matcher call = TASK_CALL.matcher(chain);
            if (call.find()) {
                return call.group(3);
            }
            if (DELEGATED.matcher(chain).find()) {
                return valName(brace);
            }
            Matcher block = SUITE_BLOCK.matcher(chain);
            return block.matches() ? block.group(1) : null;
        }

        /** The name of the val a Kotlin delegate in front of this block declares: val x by .... */
        String valName(int brace) {
            int start = chainStart(brace);
            Matcher val = VAL_BY.matcher(code.substring(Math.max(0, start - 200), start));
            return val.find() ? val.group(1) : null;
        }

        static boolean isOtherSuite(String name) {
            return name != null && !name.equals("test") && !EVERY_SUITE.matcher(name).matches();
        }

        int lineOf(int offset) {
            int line = Arrays.binarySearch(lineStart, offset);
            return line >= 0 ? line : -line - 2;
        }

        /**
         * True when the statement here sits in a block that configures a packaging/doc task and switches off that task
         * itself, in the innermost block open here; jar { test.enabled = false } disables a gate, not exempt.
         */
        boolean switchesOffOwnTask(int at) {
            int brace = enclosingBrace(at);
            Block block = brace < 0 ? null : taskBlock(brace);
            if (block == null) {
                Chosen chosen = brace < 0 ? null : chosen(brace);
                block = chosen == null || chosen.names() == null
                        || !chosen.names().stream().allMatch(n -> namesHarmlessTask(n, OWN_TASK, aliases))
                        ? null : block(chosen.owner(), chain -> true);
                if (block == null) {
                    return false;
                }
            }
            int end = back(at, true);
            char before = end == 0 ? ' ' : code.charAt(end - 1);
            if (before != '.' || literal.get(end - 1)) {
                // a bare assignment configures the block's task; test.@enabled, test.&setEnabled do not
                return "@&:".indexOf(before) < 0 && !block.each();
            }
            end = back(end - 1, true);
            String receiver = chain(chainStart(end), end);
            if (receiver.equals(block.parameter())) {
                return true; // nothing in front of it: tasks.test is not the parameter "test"
            }
            if (receiver.equals("it")) { // Kotlin configures with a receiver: "it" there is an outer lambda's
                return !block.ownParameters() && (lang != Lang.KOTLIN || block.each());
            }
            if (receiver.equals("this") || receiver.equals("delegate") && lang != Lang.KOTLIN) {
                return !block.each();
            }
            return namesHarmlessTask(receiver, LAST_ID, aliases);
        }

        /** The innermost '{' that is open at this offset, or -1; a brace in a comment or a string is none. */
        int enclosingBrace(int at) {
            if (innermost == null) { // once per file: the rules ask for it again and again
                innermost = new int[code.length() + 1];
                Deque<Integer> open = new ArrayDeque<>();
                for (int k = 0; k <= code.length(); k++) {
                    innermost[k] = open.isEmpty() ? -1 : open.peek();
                    if (k == code.length() || literal.get(k)) {
                        continue;
                    }
                    if (code.charAt(k) == '{') {
                        open.push(k);
                    } else if (code.charAt(k) == '}' && !open.isEmpty()) {
                        open.pop();
                    }
                }
            }
            return innermost[Math.max(0, Math.min(at, code.length()))];
        }

        /**
         * The block this brace opens, when the chain in front names packaging/doc tasks: jar, tasks.named("jar"),
         * tasks.withType(Jar); a name only mentioned (project.hasProperty('jar')) opens none.
         */
        Block taskBlock(int brace) {
            return block(brace, chain -> namesHarmlessTask(chain, OWN_TASK, aliases));
        }

        /** The block this brace opens, when the chain in front of it names tasks that {@code names} accepts. */
        Block block(int brace, Predicate<String> names) {
            String chain = chain(chainStart(brace), brace);
            Matcher how = CONFIGURER.matcher(chain);
            if (!how.find() || !names.test(chain.substring(0, how.start()))) {
                return null;
            }
            Matcher head = CLOSURE_HEAD.matcher(code).region(brace + 1, code.length());
            return new Block("each".equals(how.group(1)) || "forEach".equals(how.group(1)), parameterOf(brace),
                    head.lookingAt() && isCode(brace + 1, head.end()));
        }

        boolean isCode(int from, int to) {
            int next = literal.nextSetBit(from);
            return next < 0 || next >= to;
        }

        /**
         * Where the chain ending at {@code end} starts: dotted names with their arguments and blocks; a chain hanging
         * on something else (a string, a bracket, .@) starts at that joint.
         */
        int chainStart(int end) {
            int k = end;
            while (true) {
                for (int open = opening(back(k, false) - 1); open >= 0; open = opening(back(k, false) - 1)) {
                    k = open; // arguments, type arguments and blocks, right to left
                }
                int name = back(k, false);
                while (name > 0 && isNameChar(name - 1)) {
                    name--;
                }
                if (name == back(k, false)) {
                    return k; // no name here: the chain hangs on what stands in front
                }
                int joint = back(name, true);
                char before = joint == 0 || literal.get(joint - 1) ? ' ' : code.charAt(joint - 1);
                if ("@&:".indexOf(before) >= 0) {
                    return joint - 1; // x.@name, x.&name, x::name: a member of x, not the name itself
                }
                if (before != '.') {
                    return name;
                }
                joint--;
                if (joint > 0 && code.charAt(joint - 1) == '?') {
                    joint--;
                } else if (joint > 1 && code.startsWith("!!", joint - 2)) {
                    joint -= 2;
                }
                k = back(joint, true);
            }
        }

        boolean isNameChar(int k) {
            char c = code.charAt(k);
            return !literal.get(k) && (c == '$' || Character.isJavaIdentifierPart(c) && !Character.isIdentifierIgnorable(c));
        }

        /** The offset behind the last character before {@code k} that is no blank (or no white space at all). */
        int back(int k, boolean overLines) {
            while (k > 0 && !literal.get(k - 1) && (overLines ? Character.isWhitespace(code.charAt(k - 1))
                    : code.charAt(k - 1) == ' ' || code.charAt(k - 1) == '\t')) {
                k--;
            }
            return k;
        }

        /** The bracket that the one at {@code close} closes: ( ), { } or the < > of type arguments; else -1. */
        int opening(int close) {
            int kind = close < 0 || literal.get(close) ? -1 : ")}>".indexOf(code.charAt(close));
            if (kind < 0) {
                return -1;
            }
            int depth = 0;
            for (int k = close; k >= 0; k--) {
                char c = code.charAt(k);
                if (literal.get(k)) {
                    continue;
                }
                if (c == ")}>".charAt(kind)) {
                    depth++;
                } else if (c == "({<".charAt(kind)) {
                    if (--depth == 0) {
                        return k;
                    }
                } else if (kind == 2 && !Character.isLetterOrDigit(c) && " \t\n.,?*_$".indexOf(c) < 0) {
                    return -1; // "a > b" or "->", not type arguments
                }
            }
            return -1;
        }

        /** The chain's text without white space; a block in it is reduced to {} - what it says names no task. */
        String chain(int from, int to) {
            StringBuilder chain = new StringBuilder();
            for (int k = from; k < to; k++) {
                char c = code.charAt(k);
                if (literal.get(k)) {
                    chain.append(c);
                } else if (c == '{') {
                    chain.append("{}");
                    for (int depth = 0; k < to; k++) {
                        if (!literal.get(k) && code.charAt(k) == '{') {
                            depth++;
                        } else if (!literal.get(k) && code.charAt(k) == '}' && --depth == 0) {
                            break;
                        }
                    }
                } else if (!Character.isWhitespace(c)) {
                    chain.append(c);
                }
            }
            return chain.toString();
        }
    }

    /**
     * True when the chain names gate Test tasks by type (withType(Test)), name (named("test")), accessor (test,
     * tasks.test) or provider (named("test").get()).
     */
    static boolean namesGateTest(String chain, Pattern accessor) {
        chain = PROVIDED.matcher(chain).replaceFirst("");
        if (TEST_TYPE.matcher(chain).find()) {
            return true;
        }
        Matcher call = TASK_CALL.matcher(chain);
        if (call.find()) {
            return call.group(3) != null && GATE_TEST.matcher(call.group(3)).matches();
        }
        Matcher name = accessor.matcher(chain);
        return name.find() && GATE_TEST.matcher(name.group(1)).matches();
    }

    /** True when the call chain names packaging/doc tasks by name or by type, not merely mentions one. */
    static boolean namesHarmlessTask(String chain, Pattern accessor, Set<String> aliases) {
        Matcher call = TASK_CALL.matcher(chain);
        if (call.find()) {
            return Stream.of(1, 3, 4, 5).anyMatch(g -> HARMLESS_NAME.matcher("" + call.group(g)).matches()
                    && (g == 3 || !aliases.contains(call.group(g))));
        }
        Matcher name = accessor.matcher(chain);
        return name.find() && HARMLESS_NAME.matcher(name.group(1)).matches();
    }

    /**
     * A Java source line as javac reads it (JLS 3.3, 3.8): Unicode escapes are resolved first, and a character
     * ignorable in an identifier (U+0000, a soft hyphen, a zero-width space) does not count in one: @Dis&#92;u0061bled
     * and @Dis<U+00AD>abled compile as @Disabled.
     */
    static String asJavacReads(String line) {
        StringBuilder unescaped = new StringBuilder(line.length());
        int backslashes = 0; // a backslash after an odd number of them starts no escape
        for (int i = 0; i < line.length(); i++) {
            char c = line.charAt(i);
            int digits = i + 1;
            while (c == '\\' && digits < line.length() && line.charAt(digits) == 'u') {
                digits++;
            }
            if (c == '\\' && backslashes % 2 == 0 && digits > i + 1 && digits + 4 <= line.length()
                    && line.substring(digits, digits + 4).matches("[0-9a-fA-F]{4}")) {
                char escaped = (char) Integer.parseInt(line.substring(digits, digits + 4), 16);
                unescaped.append(escaped == '\r' ? '\n' : escaped); // an escaped line end ends a comment as well
                i = digits + 3;
                backslashes = 0;
            } else {
                unescaped.append(c);
                backslashes = c == '\\' ? backslashes + 1 : 0;
            }
        }
        StringBuilder read = new StringBuilder(unescaped.length());
        boolean identifier = false;
        for (int i = 0, c; i < unescaped.length(); i += Character.charCount(c)) {
            c = unescaped.codePointAt(i);
            if (Character.isIdentifierIgnorable(c)) {
                if (identifier) {
                    continue;
                }
            } else {
                identifier = Character.isJavaIdentifierPart(c);
            }
            read.appendCodePoint(c);
        }
        return read.toString();
    }

    /**
     * Reads a source as its compiler does, as far as the rules need it (Source); a template's ${...} is code again.
     * Block comments nest in Kotlin only, a Groovy / starts a slashy string only where a regular expression may follow,
     * $/.../$ is a string, a text block or raw string ends at its own three quotes.
     */
    static final class Lexer {
        /** After a Groovy keyword a slash starts a string; after a name, literal or this/null/true/false it divides. */
        static final Set<String> GROOVY_KEYWORDS = Set.of("as", "def", "in", "trait", "threadsafe", "var", "boolean",
                "char", "byte", "short", "int", "long", "float", "double", "abstract", "assert", "break", "case", "catch",
                "class", "const", "continue", "default", "do", "else", "enum", "extends", "final", "finally", "for", "if",
                "goto", "implements", "import", "instanceof", "interface", "native", "new", "package", "private",
                "protected", "public", "return", "static", "strictfp", "super", "switch", "synchronized", "throw",
                "throws", "transient", "try", "void", "volatile", "while");

        final Lang lang;
        final String s;
        final char[] code;
        final BitSet literal = new BitSet();
        final Deque<Character> open = new ArrayDeque<>(); // Groovy: a line break inside ( ) or [ ] is no token
        boolean regex = true; // Groovy: a '/' here starts a slashy string
        boolean afterTry; // Groovy: "try (" keeps its line breaks
        int i;

        Lexer(Lang lang, String text) {
            this.lang = lang;
            this.s = text;
            this.code = text.toCharArray();
            if (lang == Lang.PROPERTIES || lang == Lang.FEATURE) {
                commentLines();
                return;
            }
            scriptHeader();
            code(false);
        }

        /** Feature and properties files know only comment lines: '#', in a properties file '!' as well. */
        void commentLines() {
            for (int start = 0; start < s.length(); start = lineEnd(start) + 1) {
                int first = start;
                while (first < lineEnd(start) && s.charAt(first) <= ' ') {
                    first++;
                }
                if (at(first) == '#' || at(first) == '!' && lang == Lang.PROPERTIES) {
                    blank(start, lineEnd(start));
                }
            }
        }

        /** "#!" lines at a script's very start are a comment (Groovy: after blanks too, line after line). */
        void scriptHeader() {
            int start = 0;
            while (lang == Lang.GROOVY && (at(start) == ' ' || at(start) == '\t')) {
                start++;
            }
            while (lang != Lang.JAVA && s.startsWith("#!", start)) {
                i = lineEnd(start);
                blank(start, i);
                start = lang == Lang.GROOVY ? i + 1 : s.length();
            }
        }

        /** Code up to the end of the text or, in a string template, to the brace that closes it. */
        void code(boolean template) {
            int depth = 0;
            while (i < s.length()) {
                char c = s.charAt(i);
                char next = at(i + 1);
                if (c == '/' && next == '/') {
                    blank(i, lineEnd(i));
                    i = lineEnd(i);
                    if (!inParens()) {
                        token(true);
                    }
                } else if (c == '/' && next == '*') {
                    blockComment();
                } else if (c == '"' || c == '\'') {
                    quoted(c);
                    token(false);
                } else if (c == '`' && lang == Lang.KOTLIN) {
                    backticked();
                } else if (c == '$' && next == '/' && lang == Lang.GROOVY && dollarSlashy()) {
                    token(false);
                } else if (c == '/' && lang == Lang.GROOVY && regex && slashy()) {
                    token(false);
                } else if (isWordStart(i)) {
                    int from = i;
                    while (i < s.length() && isWordStart(i)) {
                        i += Character.charCount(s.codePointAt(i));
                    }
                    String word = s.substring(from, i);
                    token(GROOVY_KEYWORDS.contains(word));
                    afterTry = word.equals("try");
                } else if (c == '{' || c == '(' || c == '[') {
                    depth += c == '{' ? 1 : 0;
                    open.push(c == '(' && afterTry ? 't' : c);
                    token(true);
                    i++;
                } else if (c == '}' || c == ')' || c == ']') {
                    if (c == '}' && depth-- == 0) {
                        if (template) {
                            return;
                        }
                        depth = 0;
                    }
                    open.poll();
                    token(false);
                    i++;
                } else if (c == '\n') {
                    if (!inParens()) {
                        token(true);
                    }
                    i++;
                } else if (c == ' ' || c == '\t') {
                    i++;
                } else if (c == '\\' && next == '\n') {
                    i += 2; // Groovy: an escaped line break is white space
                } else if ((c == '+' || c == '-') && next == c) {
                    token(false); // after ++ and -- a slash divides
                    i += 2;
                } else {
                    token(true);
                    i++;
                }
            }
        }

        void token(boolean regexMayFollow) {
            regex = regexMayFollow;
            afterTry = false;
        }

        boolean inParens() {
            return !open.isEmpty() && (open.peek() == '(' || open.peek() == '[');
        }

        boolean isWordStart(int k) {
            int c = s.codePointAt(k);
            return c < 128 ? c == '$' || c == '_' || Character.isLetterOrDigit(c)
                    : Character.isJavaIdentifierPart(c) && !Character.isIdentifierIgnorable(c);
        }

        void blockComment() {
            int from = i;
            i += 2;
            for (int depth = 1; depth > 0 && i < s.length(); ) {
                if (s.startsWith("*/", i)) {
                    depth--;
                    i += 2;
                } else if (s.startsWith("/*", i) && lang == Lang.KOTLIN) {
                    depth++; // Kotlin comments nest, Java and Groovy end at the first */
                    i += 2;
                } else {
                    i++;
                }
            }
            blank(from, Math.min(i, s.length()));
            // Groovy takes a comment that ends its line for the line break itself
            if (!inParens() && s.substring(Math.min(i, s.length()), lineEnd(i)).isBlank()) {
                token(true);
            }
        }

        /** A quoted literal: "..." and '...' end with their line, three quotes open one that does not. */
        void quoted(char quote) {
            int from = i;
            boolean triple = s.startsWith(String.valueOf(quote).repeat(3), i) && (quote == '"' || lang == Lang.GROOVY);
            boolean raw = triple && lang == Lang.KOTLIN;
            boolean templates = quote == '"' && lang != Lang.JAVA;
            int dollars = 0; // Kotlin: $$"..." takes $${ } for a template
            while (lang == Lang.KOTLIN && from > dollars && s.charAt(from - dollars - 1) == '$') {
                dollars++;
            }
            boolean gstring = false; // Groovy: a string with a $ ends at the first three quotes
            i += triple ? 3 : 1;
            while (i < s.length()) {
                char c = s.charAt(i);
                int run = 1;
                while ((c == quote || c == '$') && at(i + run) == c) {
                    run++;
                }
                if (c == '\\' && !raw) {
                    i += at(i + 1) == '\n' && !triple && lang != Lang.GROOVY ? 1 : 2; // only Groovy escapes a line break
                } else if (c == '\n' && !triple) {
                    break; // unterminated: the literal ends with its line
                } else if (c == quote && !triple) {
                    i++;
                    break;
                } else if (c == quote && run >= 3) {
                    // Kotlin closes with the last three quotes of a run, Java with the first; Groovy takes one or
                    // two quotes in front of the closing three into the string
                    i += lang == Lang.KOTLIN || lang == Lang.GROOVY && !gstring && run < 6 ? run : 3;
                    break;
                } else if (c == '$' && templates && lang == Lang.GROOVY) {
                    gstring = true;
                    if (at(i + 1) == '{') {
                        from = template(from, i + 2);
                    }
                    i++;
                } else if (c == '$' && templates) {
                    if (at(i + run) == '`' && lineEnd(i) > s.indexOf('`', i + run + 1) && s.indexOf('`', i + run + 1) > i + run + 1) {
                        i = s.indexOf('`', i + run + 1); // $`a name`: its quotes and braces are part of the name
                    } else if (at(i + run) == '{' && run >= Math.max(dollars, 1)) {
                        from = template(from, i + run + 1);
                    } else {
                        i += run - 1;
                    }
                    i++;
                } else {
                    i++;
                }
            }
            literal.set(from, Math.min(i, s.length()));
        }

        /** Kotlin `a name`: an identifier that may hold quotes and braces. */
        void backticked() {
            int close = s.indexOf('`', i + 1);
            if (close > i + 1 && close < lineEnd(i)) {
                literal.set(i, close + 1);
                i = close;
            }
            i++;
        }

        /** The code of a template behind "${" (the string so far is literal): returns the brace that closes it. */
        int template(int from, int codeStart) {
            literal.set(from, codeStart);
            i = codeStart;
            open.push('{');
            token(true);
            code(true);
            open.poll();
            return i;
        }

        /**
         * Groovy /.../ where a regular expression may start. The lexer takes the longest text it can: an escaped
         * slash ends the literal only when no other slash does. A $name or ${ makes it a GString.
         */
        boolean slashy() {
            int end = -1;
            for (int j = i + 1; j < s.length() && s.charAt(j) != '\0'; j++) {
                char c = s.charAt(j);
                if (c == '\\' && at(j + 1) == '/') {
                    end = ++j + 1;
                } else if (c == '/') {
                    end = j + 1;
                    break;
                } else if (c == '$' && interpolates(j + 1)) {
                    gstring(j, false);
                    return true;
                }
            }
            if (end < 0) {
                return false; // no closing slash: a division
            }
            literal.set(i, end);
            i = end;
            return true;
        }

        /**
         * Groovy $/.../$. "$/" and "$$" are escapes - or a lone dollar and what follows it - so every reading is
         * followed and the longest literal wins, as in the lexer; a $name or ${ reached first makes it a GString.
         */
        boolean dollarSlashy() {
            int end = -1;
            int gstring = -1;
            int lastDollar = s.lastIndexOf('$');
            boolean here = true;
            boolean next = false;
            boolean afterNext = false;
            for (int p = i + 2; p <= lastDollar && (here || next || afterNext); p++) {
                char c = s.charAt(p);
                char d = at(p + 1);
                if (here && c == '$') {
                    afterNext |= d == '$' || d == '/';
                    if (interpolates(p + 1)) {
                        gstring = p;
                    } else {
                        next = true;
                    }
                } else if (here && c == '/' && d == '$') {
                    end = p > i + 2 ? p + 2 : end;
                } else if (here && c != '\0') {
                    next = true;
                }
                here = next;
                next = afterNext;
                afterNext = false;
            }
            if (end > gstring) {
                literal.set(i, end);
                i = end;
            } else if (gstring >= 0) {
                gstring(gstring, true);
            }
            return end >= 0 || gstring >= 0;
        }

        /** The rest of a slashy or dollar-slashy GString from its first $: templates, escapes, the closing mark. */
        void gstring(int firstDollar, boolean dollarSlashy) {
            int from = i;
            i = firstDollar;
            while (i < s.length()) {
                char c = s.charAt(i);
                char next = at(i + 1);
                if (dollarSlashy ? c == '/' && next == '$' : c == '/') {
                    i += dollarSlashy ? 2 : 1;
                    break;
                } else if (c == '$' && next == '{') {
                    from = template(from, i + 2);
                    i++;
                } else if (dollarSlashy ? c == '$' && (next == '$' || next == '/') : c == '\\' && next == '/') {
                    i += 2;
                } else {
                    i++;
                }
            }
            literal.set(from, Math.min(i, s.length()));
        }

        /** Groovy: a dollar in a slashy string starts a template only in front of a name or a brace. */
        boolean interpolates(int k) {
            int c = k < s.length() ? s.codePointAt(k) : 0;
            return c == '{' || c == '_' || c < 128 && Character.isLetter(c) || c >= 128 && Character.isJavaIdentifierPart(c);
        }

        char at(int k) {
            return k < s.length() ? s.charAt(k) : '\0';
        }

        int lineEnd(int k) {
            int end = s.indexOf('\n', Math.min(k, s.length()));
            return end < 0 ? s.length() : end;
        }

        void blank(int from, int to) {
            for (int k = from; k < to; k++) {
                if (code[k] != '\n') {
                    code[k] = ' ';
                }
            }
        }
    }

    static boolean allowed(Finding f, List<Allow> allows) {
        for (Allow a : allows) {
            if (a.ruleId().equals(f.rule().id()) && (a.line() < 0 || a.line() == f.line())
                    && a.matcher().matches(Path.of(f.path()))) {
                return true;
            }
        }
        return false;
    }

    static List<Allow> readAllowlist(Path file) throws IOException {
        List<Allow> list = new ArrayList<>();
        if (file == null || !Files.isRegularFile(file)) {
            return list;
        }
        for (String raw : read(file, StandardCharsets.UTF_8).lines().toList()) {
            String line = raw.replaceAll("#.*$", "").trim();
            if (line.isEmpty()) {
                continue;
            }
            String[] entry = allowEntry(line);
            if (entry != null) {
                String glob = entry[0];
                int allowLine = -1;
                Matcher lm = ALLOW_LINE_SUFFIX.matcher(glob);
                if (lm.matches()) {
                    glob = lm.group(1);
                    allowLine = Integer.parseInt(lm.group(2));
                }
                list.add(new Allow(FileSystems.getDefault().getPathMatcher("glob:" + glob), allowLine, entry[1]));
            }
        }
        return list;
    }

    /**
     * One allowlist line without its comment as {glob, rule id}, read from its end: a last token like a rule id ([A-Z],
     * digits) is the rule id, all before it the glob (it may hold spaces); else the first two tokens; null with fewer.
     */
    static String[] allowEntry(String line) {
        String[] parts = line.split("\\s+");
        if (parts.length < 2) {
            return null;
        }
        String last = parts[parts.length - 1];
        if (ALLOW_RULE.matcher(last).matches()) {
            return new String[] {line.substring(0, line.length() - last.length()).trim(), last};
        }
        return new String[] {parts[0], parts[1]};
    }

    static Rule rule(String id, Kind kind, String regex, boolean includeComments, String why) {
        return new Rule(id, kind, Pattern.compile(regex), includeComments, why);
    }

    static String abbreviate(String s) {
        return s.length() <= 100 ? s : s.substring(0, 97) + "...";
    }
}
