// Single-device policy: application -> Sony EQ -> KT DAC. No fallback sink.
#include <pipewire/pipewire.h>
#include <sys/inotify.h>
#include <unistd.h>

static struct pw_core *core;
static struct pw_main_loop *loop;
static uint32_t sink_id = PW_ID_ANY;
static struct spa_list nodes = SPA_LIST_INIT(&nodes);

enum role { PLAYER, EQ_IN, EQ_OUT, DAC };
struct node {
    struct spa_list item;
    uint32_t id, port[2];
    enum role role;
    struct pw_proxy *link[2]; // Owned by the output end.
};

static struct node *find_node(uint32_t id)
{
    struct node *n;
    spa_list_for_each(n, &nodes, item)
        if (n->id == id)
            return n;
    return NULL;
}

// Ports can arrive in either order, including players already running at plug-in.
static void connect_ports(void)
{
    struct node *n, *eq = NULL, *dac = NULL;
    spa_list_for_each(n, &nodes, item) {
        if (n->role == EQ_IN) eq = n;
        if (n->role == DAC) dac = n;
    }
    spa_list_for_each(n, &nodes, item) {
        if (n->role != PLAYER && n->role != EQ_OUT) continue;
        struct node *target = n->role == PLAYER ? eq : dac;
        for (int i = 0; i < 2; i++) {
            if (!target || !target->port[i] || !n->port[i]) {
                if (n->link[i]) pw_proxy_destroy(n->link[i]);
                n->link[i] = NULL;
                continue;
            }
            if (n->link[i]) continue;
            struct pw_properties *p = pw_properties_new(
                PW_KEY_LINK_PASSIVE, n->role == EQ_OUT ? "true" : "false", NULL);
            pw_properties_setf(p, PW_KEY_LINK_OUTPUT_PORT, "%u", n->port[i]);
            pw_properties_setf(p, PW_KEY_LINK_INPUT_PORT, "%u", target->port[i]);
            n->link[i] = pw_core_create_object(core, "link-factory",
                PW_TYPE_INTERFACE_Link, PW_VERSION_LINK, &p->dict, 0);
            pw_properties_free(p);
        }
    }
}

static void added(void *data, uint32_t id, uint32_t permissions, const char *type,
                  uint32_t version, const struct spa_dict *props)
{
    (void)data; (void)permissions; (void)version;
    if (!props) return;
    if (spa_streq(type, PW_TYPE_INTERFACE_Node)) {
        const char *name = spa_dict_lookup(props, PW_KEY_NODE_NAME);
        const char *media = spa_dict_lookup(props, PW_KEY_MEDIA_CLASS);
        enum role role;
        if (spa_streq(name, "sony_wh1000xm5_eq")) role = EQ_IN;
        else if (spa_streq(name, "sony_wh1000xm5_eq_output")) role = EQ_OUT;
        else if (spa_streq(name, "kt_headphones")) role = DAC;
        else if (spa_streq(media, "Stream/Output/Audio")) role = PLAYER;
        else return;
        struct node *n = calloc(1, sizeof(*n));
        n->id = id;
        n->role = role;
        spa_list_append(&nodes, &n->item);
    } else if (spa_streq(type, PW_TYPE_INTERFACE_Port)) {
        const char *parent = spa_dict_lookup(props, PW_KEY_NODE_ID);
        struct node *n = parent ? find_node(atoi(parent)) : NULL;
        if (!n) return;
        const char *dir = spa_dict_lookup(props, PW_KEY_PORT_DIRECTION);
        bool output = n->role == PLAYER || n->role == EQ_OUT;
        if (!spa_streq(dir, output ? "out" : "in")) return;
        const char *ch = spa_dict_lookup(props, PW_KEY_AUDIO_CHANNEL);
        if (spa_streq(ch, "FL") || spa_streq(ch, "MONO")) n->port[0] = id;
        if (spa_streq(ch, "FR") || spa_streq(ch, "MONO")) n->port[1] = id;
        connect_ports();
    }
}

static void removed(void *data, uint32_t id)
{
    (void)data;
    struct node *n, *tmp;
    spa_list_for_each_safe(n, tmp, &nodes, item) {
        for (int i = 0; i < 2; i++) {
            if (n->port[i] == id) n->port[i] = 0;
            if (n->id == id && n->link[i]) pw_proxy_destroy(n->link[i]);
        }
        if (n->id == id) {
            spa_list_remove(&n->item);
            free(n);
        }
    }
    connect_ports();
}

static void error(void *data, uint32_t id, int seq, int res, const char *msg)
{
    (void)data; (void)seq;
    fprintf(stderr, "PipeWire: %s (%d)\n", msg, res);
    // The adapter factory can fail asynchronously during USB enumeration.
    // Restart on sink failure, not when a short-lived player disappears.
    if (id == sink_id || (id == PW_ID_CORE && res == -EPIPE)) exit(1);
}

static void unplugged(void *data, int fd, uint32_t mask)
{
    (void)data; (void)fd; (void)mask;
    pw_main_loop_quit(loop); // The path unit starts a fresh client on reconnect.
}

int main(int argc, char **argv)
{
    if (argc != 3) return 1;
    int fd = inotify_init1(IN_CLOEXEC | IN_NONBLOCK);
    if (fd < 0 || inotify_add_watch(fd, argv[2], IN_DELETE_SELF | IN_MOVE_SELF | IN_DONT_FOLLOW) < 0)
        return errno == ENOENT ? 0 : 1;

    pw_init(NULL, NULL);
    loop = pw_main_loop_new(NULL);
    struct pw_loop *l = pw_main_loop_get_loop(loop);
    if (!pw_loop_add_io(l, fd, SPA_IO_IN, true, unplugged, NULL)) return 1;
    struct pw_context *ctx = pw_context_new(l, NULL, 0);
    core = pw_context_connect(ctx, NULL, 0);
    if (!core) return 1;
    static const struct pw_core_events events = { PW_VERSION_CORE_EVENTS, .error = error };
    static const struct pw_registry_events registry_events = {
        PW_VERSION_REGISTRY_EVENTS, .global = added, .global_remove = removed
    };
    struct spa_hook hook, registry_hook;
    pw_core_add_listener(core, &hook, &events, NULL);
    struct pw_registry *registry = pw_core_get_registry(core, PW_VERSION_REGISTRY, 0);
    pw_registry_add_listener(registry, &registry_hook, &registry_events, NULL);

    struct pw_properties *p = pw_properties_new(
        "factory.name", "api.alsa.pcm.sink", PW_KEY_NODE_NAME, "kt_headphones",
        PW_KEY_MEDIA_CLASS, "Audio/Sink", "audio.format", "S16LE",
        "audio.rate", "48000", "audio.channels", "2", "audio.position", "[ FL FR ]",
        "node.suspend-on-idle", "true",
        "adapter.auto-port-config", "{ mode = dsp position = preserve }", NULL);
    pw_properties_setf(p, "api.alsa.path", "hw:%s,0", argv[1]);
    struct pw_proxy *sink = pw_core_create_object(core, "adapter",
        PW_TYPE_INTERFACE_Node, PW_VERSION_NODE, &p->dict, 0);
    pw_properties_free(p);
    if (!sink) return 1;
    sink_id = pw_proxy_get_id(sink);
    return pw_main_loop_run(loop) < 0;
}
