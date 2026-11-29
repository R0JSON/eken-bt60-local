#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/ioctl.h>
#include <sound/asound.h>

static int ctl = -1;

static long control_value(struct snd_ctl_elem_id *id) {
    struct snd_ctl_elem_value ev;
    memset(&ev, 0, sizeof(ev));
    ev.id = *id;
    if (ioctl(ctl, SNDRV_CTL_IOCTL_ELEM_READ, &ev) < 0)
        return -999999;
    return (long)ev.value.integer.value[0];
}

static void list_controls(void) {
    struct snd_ctl_elem_list list;
    memset(&list, 0, sizeof(list));
    if (ioctl(ctl, SNDRV_CTL_IOCTL_ELEM_LIST, &list) < 0) {
        perror("list");
        return;
    }
    unsigned int n = list.count;
    printf("count=%u\n", n);
    if (!n) return;
    struct snd_ctl_elem_id *ids = calloc(n, sizeof(*ids));
    memset(&list, 0, sizeof(list));
    list.space = n;
    list.pids = ids;
    if (ioctl(ctl, SNDRV_CTL_IOCTL_ELEM_LIST, &list) < 0) {
        perror("list2");
        free(ids);
        return;
    }
    for (unsigned i = 0; i < list.used; i++) {
        struct snd_ctl_elem_info info;
        memset(&info, 0, sizeof(info));
        info.id = ids[i];
        if (ioctl(ctl, SNDRV_CTL_IOCTL_ELEM_INFO, &info) < 0) {
            printf("[%u] %s (noinfo)\n", i, ids[i].name);
            continue;
        }
        long val = control_value(&ids[i]);
        printf("[%u] %s type=%u count=%u min=%ld max=%ld step=%ld val=%ld\n",
               i, ids[i].name, info.type, info.count,
               (long)info.value.integer.min, (long)info.value.integer.max,
               (long)info.value.integer.step, val);
    }
    free(ids);
}

static int set_control(const char *name, long val) {
    struct snd_ctl_elem_value ev;
    memset(&ev, 0, sizeof(ev));
    ev.id.iface = SNDRV_CTL_ELEM_IFACE_MIXER;
    strncpy((char *)ev.id.name, name, sizeof(ev.id.name) - 1);
    if (ioctl(ctl, SNDRV_CTL_IOCTL_ELEM_READ, &ev) < 0) {
        printf("read %s: %s\n", name, strerror(errno));
        return -1;
    }
    ev.value.integer.value[0] = val;
    if (ioctl(ctl, SNDRV_CTL_IOCTL_ELEM_WRITE, &ev) < 0) {
        printf("write %s: %s\n", name, strerror(errno));
        return -1;
    }
    printf("set %s=%ld\n", name, val);
    return 0;
}

static int get_control(const char *name) {
    struct snd_ctl_elem_id id;
    memset(&id, 0, sizeof(id));
    id.iface = SNDRV_CTL_ELEM_IFACE_MIXER;
    strncpy((char *)id.name, name, sizeof(id.name) - 1);
    long val = control_value(&id);
    if (val == -999999) {
        printf("get %s: %s\n", name, strerror(errno));
        return -1;
    }
    printf("%s=%ld\n", name, val);
    return 0;
}

int main(int argc, char **argv) {
    const char *dev = "/dev/snd/controlC0";
    ctl = open(dev, O_RDWR);
    if (ctl < 0) {
        perror(dev);
        return 1;
    }
    if (argc < 2 || !strcmp(argv[1], "list")) {
        list_controls();
        return 0;
    }
    if (!strcmp(argv[1], "set") && argc >= 4)
        return set_control(argv[2], atol(argv[3])) ? 1 : 0;
    if (!strcmp(argv[1], "get") && argc >= 3)
        return get_control(argv[2]) ? 1 : 0;
    fprintf(stderr, "usage: %s list | get NAME | set NAME VALUE\n", argv[0]);
    return 1;
}
